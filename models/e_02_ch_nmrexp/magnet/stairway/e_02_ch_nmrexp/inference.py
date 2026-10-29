"""Single-molecule inference boundary for the E02 NMR branch.

`E02NmrCodec` is the shared semantic-to-model seam. It constructs the same raw
NMR entries used by the dataset, then delegates status classification and peak
layout to production preprocessing and collation. Atom inventory is supplied
explicitly because inference has no reference molecular graph.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import torch
from omegaconf import DictConfig

from magnet import PATHS
from magnet.datasets_read.cat_vocab import CategoryValue, CategoricalVocabulary
from magnet.engine.device_batches import move_to_device
from magnet.mol.pyg_tools import CHARGES
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet.stairway.e_02_ch_nmrexp.data.dataset import NmrEntry
from magnet.stairway.e_02_ch_nmrexp.data.molecule_graph import E02_ISOTOPE_MAX
from magnet.stairway.e_02_ch_nmrexp.data.nmr_selection import load_nucleus_label_to_id
from magnet.stairway.e_02_ch_nmrexp.data.nmr_schema import NMR_J_SLOTS
from magnet.stairway.e_02_ch_nmrexp.data.grimace_tokenizer import require_tokenizer_matches_config
from magnet.stairway.e_02_ch_nmrexp.data.transform_preprocess_nmr import (
    NucleusMeasurementLimits,
    preprocess_nmr_entries,
)
from magnet.stairway.e_02_ch_nmrexp.dataloader.collator import collate_nmr
from magnet.generation import (
    DecodeConfig,
    GeneratedCandidate,
    ModelOperationFailed,
    generate_candidates,
)
from magnet.stairway.e_02_ch_nmrexp.model.model import SkyTowerModel
from magnet.tokenizers.from_inventory import (
    FromInventoryTokenizer,
    tokenizer_from_inventory_json,
)
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.files import resolve_path
from magnet.utils.misc import Require


class ModelInputRejected(ValueError):
    """Caller input cannot be represented by the loaded inference contract."""


_CATEGORY_VALUES_PREVIEW_CHARS = 512


def _shown_category_value(value: CategoryValue) -> str:
    """Bound one rendered category while retaining evidence from both ends."""

    shown = repr(value)
    if len(shown) > 80:
        shown = shown[:38] + "..." + shown[-39:]
    return shown


def _shown_category_values(vocabulary: CategoricalVocabulary) -> str:
    """Show leading loaded choices within one budget and count omissions."""

    shown: list[str] = []
    for value in vocabulary.id_to_value:
        value_shown = _shown_category_value(value)
        candidate = ", ".join((*shown, value_shown))
        if len(candidate) > _CATEGORY_VALUES_PREVIEW_CHARS:
            break
        shown.append(value_shown)

    remaining = len(vocabulary.id_to_value) - len(shown)
    suffix = f", ... ({remaining} more)" if remaining else ""
    return ", ".join(shown) + suffix


def _model_category_id(
        vocabulary: CategoricalVocabulary,
        value: CategoryValue,
        *,
        field: str,
) -> int:
    """Resolve one loaded category or expose a bounded, actionable mismatch."""

    try:
        return vocabulary.id_for(value)
    except KeyError:
        # The lookup error retains the complete rejected value. Suppress that
        # cause so it cannot bypass the bounded evidence assembled here.
        raise ModelInputRejected(
            f"Cannot prepare model input: {field}={_shown_category_value(value)} "
            f"has no loaded mapping. Loaded {field} values are "
            f"({_shown_category_values(vocabulary)}). "
            f"A source-backed translation is required; do not guess or replace a "
            f"known value with a missing value.",
        ) from None


def _require_matching_nmr_normalizer(
        configured_state: Mapping[str, torch.Tensor],
        checkpoint_state: Mapping[str, torch.Tensor],
) -> None:
    """Reject a checkpoint whose persisted NMR scaling disagrees with its config."""

    prefix = "nmr_encoder.nmr_numeric_normalizer."
    for name, checkpoint_value in checkpoint_state.items():
        if name.startswith(prefix):
            Require(name in configured_state) | KeyError(name)
            Require(torch.equal(configured_state[name], checkpoint_value)) | ValueError(
                "configured NMR normalization does not match the checkpoint",
            )


@dataclass(frozen=True, slots=True)
class E02NmrCodec:
    """Project caller facts through the loaded run's NMR input contract."""

    multiplicity_vocabulary: CategoricalVocabulary
    solvent_vocabulary: CategoricalVocabulary
    source_nucleus_id_by_label: dict[str, int]
    model_nucleus_id_by_source_id: dict[int, int]
    limits_by_nuc_id: dict[int, NucleusMeasurementLimits]
    node_slots: int
    allow_ordinary_hydrogen: bool

    def to_model(self, client_input: ClientNmrInput) -> dict[str, Any]:
        """Build the exact NMR and atom-inventory tensors consumed by E02."""

        Require(isinstance(client_input, ClientNmrInput)) | TypeError
        entries = tuple(
            self._source_entry(spectrum, source_entry_index=index)
            for index, spectrum in enumerate(client_input.spectra)
        )
        preprocessed = preprocess_nmr_entries(
            entries,
            limits_by_nuc_id=self.limits_by_nuc_id,
        )
        selected = tuple(
            preprocessed.entries_by_nuc_id[source_id][0]
            for source_id in sorted(
                (self.source_nucleus_id_by_label[spectrum.nucleus] for spectrum in client_input.spectra),
                key=self.model_nucleus_id_by_source_id.__getitem__,
            )
        )
        nmr, nmr_mask = collate_nmr(
            [selected],
            model_nuc_id_by_source_id=self.model_nucleus_id_by_source_id,
        )
        return {
            "nmr": nmr,
            "nmr_mask": nmr_mask,
            "atom_inventory": self._atom_inventory(client_input),
        }

    def _source_entry(self, spectrum, *, source_entry_index: int) -> NmrEntry:
        source_nucleus_id = self.source_nucleus_id_by_label[spectrum.nucleus]
        peak_count = len(spectrum.peaks)
        j_vals = []
        for peak in spectrum.peaks:
            if len(peak.j_vals) > NMR_J_SLOTS:
                raise ModelInputRejected(
                    f"Cannot prepare model input: a peak has {len(peak.j_vals)} "
                    f"J couplings, but the loaded representation has "
                    f"{NMR_J_SLOTS} slots. The source-to-input policy must resolve "
                    f"the excess; this converter will not discard couplings.",
                )
            j_vals.append([
                np.nan if value is None else value
                for value in peak.j_vals
            ] + [0.0] * (NMR_J_SLOTS - len(peak.j_vals)))

        return NmrEntry.of({
            "nmr_frequency_mhz": np.nan if spectrum.mhz is None else spectrum.mhz,
            "nmr_solvent_id": _model_category_id(
                self.solvent_vocabulary,
                "not_known" if spectrum.solvent is None else spectrum.solvent,
                field="solvent",
            ),
            "peak_count": peak_count,
            "shift_lo": [np.nan if peak.shift_lo is None else peak.shift_lo for peak in spectrum.peaks],
            "shift_hi": [np.nan if peak.shift_hi is None else peak.shift_hi for peak in spectrum.peaks],
            "integ": [np.nan if peak.integral is None else peak.integral for peak in spectrum.peaks],
            "j_vals": j_vals,
            "mult_ids": [
                _model_category_id(
                    self.multiplicity_vocabulary,
                    peak.multiplicity,
                    field="multiplicity",
                )
                for peak in spectrum.peaks
            ],
            "nuc_ids": [source_nucleus_id] * peak_count,
        }, source_entry_index=source_entry_index)

    def _atom_inventory(self, client_input: ClientNmrInput) -> dict[str, torch.Tensor]:
        atom_count = sum(entry.count for entry in client_input.atom_inventory)
        if atom_count > self.node_slots:
            raise ModelInputRejected(
                f"Cannot prepare model input: the atom inventory describes "
                f"{atom_count} atoms, but the loaded model has {self.node_slots} "
                f"slots. The molecule cannot be represented without dropping atoms, "
                f"so this converter leaves the inventory unchanged and rejects it.",
            )
        rows = [
            (entry.atomic_number, entry.isotope, entry.formal_charge)
            for entry in client_input.atom_inventory
            for _ in range(entry.count)
        ]
        for atomic_number, isotope, formal_charge in rows:
            if not 0 <= isotope <= E02_ISOTOPE_MAX:
                raise ModelInputRejected(
                    f"Cannot prepare model input: the loaded model cannot represent "
                    f"{isotope=}; supported isotope values are "
                    f"0..{E02_ISOTOPE_MAX}. Do not clamp or substitute the value.",
                )
            if formal_charge not in CHARGES:
                raise ModelInputRejected(
                    f"Cannot prepare model input: the loaded model cannot represent "
                    f"{formal_charge=}; supported formal charges are {CHARGES!r}. "
                    f"Do not clamp or substitute the value.",
                )
            if (
                not self.allow_ordinary_hydrogen
                and atomic_number == 1
                and isotope == 0
                and formal_charge == 0
            ):
                raise ModelInputRejected(
                    "Cannot prepare model input: ordinary neutral hydrogen is "
                    "represented implicitly by the loaded model. Omit entries with "
                    "atomic_number=1, isotope=0, and formal_charge=0 from the atom "
                    "inventory.",
                )

        return {
            "atom_z": torch.tensor([row[0] for row in rows], dtype=torch.long),
            "atom_isotope": torch.tensor([row[1] for row in rows], dtype=torch.long),
            "atom_formal_charge": torch.tensor([row[2] for row in rows], dtype=torch.long),
            "batch": torch.zeros(len(rows), dtype=torch.long),
        }


@dataclass(frozen=True, slots=True)
class NmrInference:
    """Loaded E02 resources for repeated single-molecule NMR inference."""

    model: SkyTowerModel
    codec: E02NmrCodec
    tokenizer: FromInventoryTokenizer
    token_contract: OutputTokenContract
    device: torch.device

    @classmethod
    def from_checkpoint(
            cls,
            *,
            checkpoint_path: str | Path,
            config: DictConfig,
            device: str | torch.device,
    ) -> NmrInference:
        """Load one checkpoint with the config and vocabularies that interpret it."""

        checkpoint_path = Path(checkpoint_path)
        Require(checkpoint_path.is_file()) | FileNotFoundError(checkpoint_path)
        cfg = config
        tokenizer_inventory_path = Path(resolve_path(
            cfg["x-grimace-token-inventory-path"],
            base=PATHS.DATASETS,
        ))
        nmr_vocab_dir = Path(resolve_path(cfg.nmr_vocab.path, base=PATHS.DATASETS)).parent
        Require(tokenizer_inventory_path.is_file()) | FileNotFoundError(tokenizer_inventory_path)
        Require(nmr_vocab_dir.is_dir()) | NotADirectoryError(nmr_vocab_dir)
        source_nucleus_ids = load_nucleus_label_to_id(nmr_vocab_dir / "nuc_vocab.json")
        model_labels = tuple(cfg.model.nmr_encoder.nucleus_labels)
        model_nucleus_id_by_source_id = {
            source_nucleus_ids[label]: model_id
            for model_id, label in enumerate(model_labels)
        }
        limits_by_nuc_id = {
            source_nucleus_ids[label]: NucleusMeasurementLimits(
                shift=tuple(values.shift),
                max_shift_width=float(values.max_shift_width),
                mhz=tuple(values.mhz),
                max_j=float(values.max_j),
            )
            for label, values in cfg.nmr_measurement_limits.by_label.items()
        }
        allow_ordinary_hydrogen = (
            cfg.dataset.views.train.transforms.preprocess_mol.graph_input.add_ordinary_hydrogens
        )
        Require(type(allow_ordinary_hydrogen) is bool) | TypeError
        codec = E02NmrCodec(
            multiplicity_vocabulary=CategoricalVocabulary.from_json(nmr_vocab_dir / "mult_vocab.json"),
            solvent_vocabulary=CategoricalVocabulary.from_json(nmr_vocab_dir / "solvent_vocab.json"),
            source_nucleus_id_by_label={label: source_nucleus_ids[label] for label in model_labels},
            model_nucleus_id_by_source_id=model_nucleus_id_by_source_id,
            limits_by_nuc_id=limits_by_nuc_id,
            node_slots=int(cfg.model.node_slots),
            allow_ordinary_hydrogen=allow_ordinary_hydrogen,
        )

        model = SkyTowerModel(cfg.model)
        payload = torch.load(checkpoint_path, map_location="cpu", weights_only=True)
        Require(isinstance(payload, Mapping) and isinstance(payload.get("model"), Mapping)) | TypeError(
            "checkpoint must contain a model state dictionary",
        )
        model_state = payload["model"]
        _require_matching_nmr_normalizer(model.state_dict(), model_state)
        model.load_state_dict(model_state, strict=True)
        device = torch.device(device)
        model = model.to(device).eval()

        token_contract = OutputTokenContract.of(**cfg.objective.token_contract)
        tokenizer = tokenizer_from_inventory_json(tokenizer_inventory_path)
        require_tokenizer_matches_config(
            tokenizer,
            expected_vocab_size=token_contract.vocab_size,
            expected_special_token_ids=token_contract.id_name_map(),
        )
        Require(len(codec.multiplicity_vocabulary) <= cfg.model.nmr_encoder.mult_vocab_size) | ValueError
        Require(len(codec.solvent_vocabulary) <= cfg.model.nmr_encoder.solvent_vocab_size) | ValueError
        return cls(
            model=model,
            codec=codec,
            tokenizer=tokenizer,
            token_contract=token_contract,
            device=device,
        )

    def generate(
            self,
            client_input: ClientNmrInput,
            *,
            decode: DecodeConfig,
            seed: int | None = None,
    ) -> tuple[GeneratedCandidate, ...]:
        """Encode one semantic NMR input and return likelihood-ranked candidates.

        ModelOperationFailed chains errors from encode_nmr or decoder.generate.
        """

        model_input = move_to_device(
            self.codec.to_model(client_input),
            device=self.device,
            non_blocking=False,
        )
        with torch.inference_mode():
            operation = partial(self.model.encode_nmr, **model_input)
            try:
                encoding = operation()
            except Exception as error:
                raise ModelOperationFailed("encode_nmr did not return usable output") from error
            candidates, = generate_candidates(
                decoder=self.model.decoder,
                encoder_hidden_states=self.model.decoder_sources(encoding),
                tokenizer=self.tokenizer,
                token_contract=self.token_contract,
                decode=decode,
                seed=seed,
            )
            return candidates
