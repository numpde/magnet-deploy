"""
Single-molecule inference boundary for the trained molecule-generation model.

The public facade loads a checkpoint with its resolved run configuration and
the tokenizer and NMR vocabularies needed to interpret it. It accepts either a
SMILES string for the GNN branch or a semantic 1H NMR record with atom counts
for the NMR branch, converts that input to model tensors, and returns decoded
GRIMACE candidates. The caller must provide artifacts from the same trained
run; this module checks local compatibility but cannot establish artifact
provenance.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import torch
from omegaconf import OmegaConf

from magnet.datasets_read.cat_vocab import CategoryValue, CategoricalVocabulary
from magnet.engine.device_batches import move_to_device
from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    Client1HNmrPeak,
    _atom_symbol_from_z,
    _atom_z_from_symbol,
)
from magnet.stairway.e_01_jvae_nmrexp.data.molecule_inputs import pyg_batch_from_preprocessed_mols
from magnet.stairway.e_01_jvae_nmrexp.data.nmr_schema import NMR_J_SLOTS
from magnet.stairway.e_01_jvae_nmrexp.data.transform_preprocess_mol import MoleculePreprocessPolicy
from magnet.stairway.e_01_jvae_nmrexp.model.model import EncodedBranch, SkyTowerModel
from magnet.tokenizers.from_inventory import FromInventoryTokenizer, tokenizer_from_inventory_json
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.misc import Require, is_positive_int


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


def _describe_value(value: object) -> str:
    """Format an exact value-and-type description for boundary errors."""

    return f"{value!r} (type={type(value).__name__})"


def _is_plain_int(value: object) -> bool:
    """Return whether a value is an integer, excluding booleans."""

    return type(value) is int


def _atom_z_rows_from_counts(atom_counts: Mapping[str, int]) -> list[int]:
    """
    Expand element counts into deterministic model-facing atomic-number rows.

    A client record such as `{ "C": 2, "O": 1 }` becomes `[6, 6, 8]`.
    This function owns the ordering instead of relying on JSON key order.
    `AtomPrototypes.formula_order` may still reorder the rows later when the
    resolved configuration enables that behavior.
    """

    rows: list[int] = []

    for symbol in sorted(atom_counts, key=_atom_z_from_symbol):
        atom_z = _atom_z_from_symbol(symbol)
        rows.extend([atom_z] * atom_counts[symbol])

    return rows


def _atom_counts_from_z_rows(atom_z_rows: list[int]) -> dict[str, int]:
    """Convert model atomic-number rows back into client element counts."""

    atom_counts: dict[str, int] = { }

    for atom_z in sorted(atom_z_rows):
        symbol = _atom_symbol_from_z(atom_z)
        # TODO: Express element counting without an empty `.get()` default.
        atom_counts[symbol] = atom_counts.get(symbol, 0) + 1

    return atom_counts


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
            "A source-backed translation is required; do not guess or replace a "
            "known value with a missing value."
        ) from None


def _model_j_vals(values: tuple[float, ...]) -> list[float]:
    """Pad one client J-coupling list to the fixed NMRExp model width."""

    if len(values) > NMR_J_SLOTS:
        raise ModelInputRejected(
            f"Cannot prepare model input: a peak has {len(values)} J couplings, "
            f"but the loaded representation has {NMR_J_SLOTS} slots. The "
            "source-to-input policy must resolve the excess; this converter "
            "will not discard couplings."
        )

    return list(values) + ([0.0] * (NMR_J_SLOTS - len(values)))


@dataclass(frozen=True, slots=True)
class DecodeConfig:
    """Generation settings passed to the GRIMACE decoder head."""

    max_new_tokens: int = 96
    # Require at least one generated token after the BOS prompt.
    min_new_tokens: int = 1
    num_return_sequences: int = 10
    num_beams: int = 1
    do_sample: bool = True
    top_k: int | None = None
    top_p: float = 0.95
    temperature: float = 0.9
    use_cache: bool = True

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__

        for name in (
                "max_new_tokens",
                "min_new_tokens",
                "num_return_sequences",
                "num_beams",
        ):
            value = getattr(self, name)

            Require(type(value) is int) | TypeError(
                f"{class_name}: generation count fields must be plain ints, "
                f"but {name = }, {_describe_value(value) = }",
            )

            Require(is_positive_int(value)) | ValueError(
                f"{class_name}: generation count fields must be >= 1, "
                f"but {name = }, {value = }",
            )

        Require(self.min_new_tokens <= self.max_new_tokens) | ValueError(
            f"{class_name}: expected min_new_tokens <= max_new_tokens, but "
            f"{self.min_new_tokens = }, {self.max_new_tokens = }",
        )

        Require(type(self.do_sample) is bool) | TypeError(
            f"{class_name}: expected bool, but {_describe_value(self.do_sample) = }",
        )

        if not self.do_sample:

            Require(self.num_return_sequences <= self.num_beams) | ValueError(
                f"{class_name}: deterministic generation expects "
                f"num_return_sequences <= num_beams, but "
                f"{self.num_return_sequences = }, {self.num_beams = }",
            )

        Require((self.top_k is None) or (type(self.top_k) is int)) | TypeError(
            f"{class_name}: expected None or plain int, but {_describe_value(self.top_k) = }",
        )

        Require((self.top_k is None) or (self.top_k >= 0)) | ValueError(
            f"{class_name}: expected >= 0 when set, but {self.top_k = }",
        )

        Require(type(self.top_p) is float) | TypeError(
            f"{class_name}: expected float, but {_describe_value(self.top_p) = }",
        )

        Require(0.0 < self.top_p <= 1.0) | ValueError(
            f"{class_name}: expected 0 < top_p <= 1, but {self.top_p = }",
        )

        Require(type(self.temperature) is float) | TypeError(
            f"{class_name}: expected float, but {_describe_value(self.temperature) = }",
        )

        Require(self.temperature > 0.0) | ValueError(
            f"{class_name}: expected > 0, but {self.temperature = }",
        )

        Require(type(self.use_cache) is bool) | TypeError(
            f"{class_name}: expected bool, but {_describe_value(self.use_cache) = }",
        )


@dataclass(frozen=True, slots=True)
class SmilesInput:
    """One molecule input for the GNN branch."""

    smiles: str
    preprocess_view: str

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__

        Require(type(self.smiles) is str) | TypeError(
            f"{class_name}: expected str, but {_describe_value(self.smiles) = }",
        )

        Require(bool(self.smiles)) | ValueError(
            f"{class_name}: expected non-empty str, but {_describe_value(self.smiles) = }",
        )

        Require(type(self.preprocess_view) is str) | TypeError(
            f"{class_name}: expected str naming a configured "
            f"dataset view, but {_describe_value(self.preprocess_view) = }",
        )

        Require(bool(self.preprocess_view)) | ValueError(
            f"{class_name}: expected non-empty str, but {_describe_value(self.preprocess_view) = }",
        )


@dataclass(frozen=True, slots=True)
class NmrPeakTensors:
    """Rectangular model tensors for the NMR peaks in one batch."""

    shift_lo: torch.Tensor
    shift_hi: torch.Tensor
    integral: torch.Tensor
    mhz: torch.Tensor
    j_vals: torch.Tensor
    mult_ids: torch.Tensor
    nuc_ids: torch.Tensor
    solvent_ids: torch.Tensor

    def __post_init__(self) -> None:
        for field_info in fields(self):
            field_name = field_info.name
            value = getattr(self, field_name)

            Require(isinstance(value, torch.Tensor)) | TypeError(
                f"{self.__class__.__name__}: expected torch.Tensor field, but {field_name = }, "
                f"{_describe_value(value) = }",
            )

    def as_model_mapping(self) -> dict[str, torch.Tensor]:
        """Return the mapping expected by `SkyTowerModel.encode_nmr(...)`."""

        return {
            field_info.name: getattr(self, field_info.name)
            for field_info in fields(self)
        }


@dataclass(frozen=True, slots=True)
class AtomFormulaTensors:
    """Formula atom rows used to initialize the atom-prototype table."""

    atom_z: torch.Tensor
    batch: torch.Tensor

    def __post_init__(self) -> None:
        for field_info in fields(self):
            field_name = field_info.name
            value = getattr(self, field_name)

            Require(isinstance(value, torch.Tensor)) | TypeError(
                f"{self.__class__.__name__}: expected torch.Tensor field, but {field_name = }, "
                f"{_describe_value(value) = }",
            )

    def as_model_mapping(self) -> dict[str, torch.Tensor]:
        """Return the mapping expected by `SkyTowerModel.encode_nmr(...)`."""

        return {
            field_info.name: getattr(self, field_info.name)
            for field_info in fields(self)
        }


@dataclass(frozen=True, slots=True)
class NmrInput:
    """
    One model-ready NMR input for the NMR encoder.

    `peaks` and `peak_mask` form the rectangular peak table consumed by the
    model. `atom_formula` supplies the formula atoms used to initialize atom
    slots before peaks are assigned to atoms.
    """

    peaks: NmrPeakTensors
    peak_mask: torch.Tensor
    atom_formula: AtomFormulaTensors

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__

        Require(isinstance(self.peaks, NmrPeakTensors)) | TypeError(
            f"{class_name}: expected NmrPeakTensors, but {_describe_value(self.peaks) = }",
        )

        Require(isinstance(self.peak_mask, torch.Tensor)) | TypeError(
            f"{class_name}: expected torch.Tensor peak mask, but {_describe_value(self.peak_mask) = }",
        )

        Require(isinstance(self.atom_formula, AtomFormulaTensors)) | TypeError(
            f"{class_name}: expected AtomFormulaTensors, "
            f"but {_describe_value(self.atom_formula) = }",
        )

        # Client parsing and collation must produce this model-facing shape.
        # `Client1HNmrCodec` performs the client-to-model normalization.
        Require(self.peak_mask.dtype == torch.bool) | TypeError(
            f"{class_name}: expected bool peak mask tensor [B, P], but "
            f"{self.peak_mask.dtype = }, {tuple(self.peak_mask.shape) = }",
        )

        Require(self.peak_mask.ndim == 2) | ValueError(
            f"{class_name}: expected bool peak mask tensor [B, P], but "
            f"{tuple(self.peak_mask.shape) = }",
        )

        (batch_size, n_peaks) = self.peak_mask.shape

        for name in ("shift_lo", "shift_hi", "integral", "mhz"):
            value = getattr(self.peaks, name)

            Require(value.ndim == 3) | ValueError(
                f"{class_name}: expected {name} tensor [B, P, 1], but "
                f"{tuple(value.shape) = }",
            )

            Require(tuple(value.shape) == (batch_size, n_peaks, 1)) | ValueError(
                f"{class_name}: expected {name} tensor to match peak mask, but "
                f"{tuple(value.shape) = }, {tuple(self.peak_mask.shape) = }",
            )

        Require(self.peaks.j_vals.ndim == 3) | ValueError(
            f"{class_name}: expected j_vals tensor [B, P, J], but "
            f"{tuple(self.peaks.j_vals.shape) = }",
        )

        Require(
            tuple(self.peaks.j_vals.shape[:2]) == (batch_size, n_peaks),
        ) | ValueError(
            f"{class_name}: expected j_vals tensor to match peak mask, but "
            f"{tuple(self.peaks.j_vals.shape) = }, {tuple(self.peak_mask.shape) = }",
        )

        for name in ("mult_ids", "nuc_ids", "solvent_ids"):
            value = getattr(self.peaks, name)

            Require(value.ndim == 2) | ValueError(
                f"{class_name}: expected {name} tensor [B, P], but "
                f"{tuple(value.shape) = }",
            )

            Require(tuple(value.shape) == (batch_size, n_peaks)) | ValueError(
                f"{class_name}: expected {name} tensor to match peak mask, but "
                f"{tuple(value.shape) = }, {tuple(self.peak_mask.shape) = }",
            )

        Require(self.atom_formula.atom_z.ndim == 1) | ValueError(
            f"{class_name}: expected formula atom_z tensor [N], but "
            f"{tuple(self.atom_formula.atom_z.shape) = }",
        )

        Require(self.atom_formula.batch.ndim == 1) | ValueError(
            f"{class_name}: expected formula batch tensor [N], but "
            f"{tuple(self.atom_formula.batch.shape) = }",
        )

        Require(
            tuple(self.atom_formula.atom_z.shape) == tuple(self.atom_formula.batch.shape),
        ) | ValueError(
            f"{class_name}: expected formula atom_z and batch tensors to align, but "
            f"{tuple(self.atom_formula.atom_z.shape) = }, "
            f"{tuple(self.atom_formula.batch.shape) = }",
        )


@dataclass(frozen=True, slots=True)
class Client1HNmrCodec:
    """Convert semantic 1H NMR labels into the model's tensor representation."""

    multiplicity_vocabulary: CategoricalVocabulary
    solvent_vocabulary: CategoricalVocabulary
    proton_nucleus_id: int

    def __post_init__(self) -> None:
        class_name = self.__class__.__name__

        Require(isinstance(self.multiplicity_vocabulary, CategoricalVocabulary)) | TypeError(
            f"{class_name}: expected CategoricalVocabulary, "
            f"but {_describe_value(self.multiplicity_vocabulary) = }",
        )

        Require(isinstance(self.solvent_vocabulary, CategoricalVocabulary)) | TypeError(
            f"{class_name}: expected CategoricalVocabulary, "
            f"but {_describe_value(self.solvent_vocabulary) = }",
        )

        Require(type(self.proton_nucleus_id) is int) | TypeError(
            f"{class_name}: expected model-local proton nucleus id, "
            f"but {_describe_value(self.proton_nucleus_id) = }",
        )

        Require(self.proton_nucleus_id >= 0) | ValueError(
            f"{class_name}: expected non-negative model-local proton nucleus id, "
            f"but {self.proton_nucleus_id = }",
        )

    @classmethod
    def from_dir(
            cls,
            path: str | Path,
            *,
            proton_nucleus_id: int,
    ) -> Client1HNmrCodec:
        """Load the vocabularies that map client labels to model IDs."""

        path = Path(path)

        Require(path.is_dir()) | NotADirectoryError(
            f"{cls.__name__}: expected NMR vocabulary directory, but {path = }",
        )

        return cls(
            multiplicity_vocabulary=CategoricalVocabulary.from_json(
                path / "mult_vocab.json",
            ),
            solvent_vocabulary=CategoricalVocabulary.from_json(
                path / "solvent_vocab.json",
            ),
            proton_nucleus_id=proton_nucleus_id,
        )

    def to_model(self, client_input: Client1HNmrInput) -> NmrInput:
        """Convert one semantic spectrum into rectangular model tensors."""

        Require(isinstance(client_input, Client1HNmrInput)) | TypeError(
            f"{self.__class__.__name__}: expected Client1HNmrInput, "
            f"but {_describe_value(client_input) = }",
        )

        atom_z_rows = _atom_z_rows_from_counts(client_input.atom_counts)
        peak_count = len(client_input.peaks)
        solvent_id = _model_category_id(
            self.solvent_vocabulary,
            client_input.solvent,
            field="solvent",
        )

        return NmrInput(
            peaks=NmrPeakTensors(
                shift_lo=torch.tensor(
                    [[[peak.shift_lo] for peak in client_input.peaks]],
                    dtype=torch.float32,
                ),
                shift_hi=torch.tensor(
                    [[[peak.shift_hi] for peak in client_input.peaks]],
                    dtype=torch.float32,
                ),
                integral=torch.tensor(
                    [[[peak.integral] for peak in client_input.peaks]],
                    dtype=torch.float32,
                ),
                mhz=torch.full(
                    (1, peak_count, 1),
                    float(client_input.mhz),
                    dtype=torch.float32,
                ),
                j_vals=torch.tensor(
                    [[_model_j_vals(peak.j_vals) for peak in client_input.peaks]],
                    dtype=torch.float32,
                ),
                mult_ids=torch.tensor(
                    [
                        [
                            _model_category_id(
                                self.multiplicity_vocabulary,
                                peak.multiplicity,
                                field="multiplicity",
                            )
                            for peak in client_input.peaks
                        ],
                    ],
                    dtype=torch.long,
                ),
                nuc_ids=torch.full(
                    (1, peak_count),
                    self.proton_nucleus_id,
                    dtype=torch.long,
                ),
                solvent_ids=torch.full(
                    (1, peak_count),
                    solvent_id,
                    dtype=torch.long,
                ),
            ),
            peak_mask=torch.ones((1, peak_count), dtype=torch.bool),
            atom_formula=AtomFormulaTensors(
                atom_z=torch.tensor(atom_z_rows, dtype=torch.long),
                batch=torch.zeros(len(atom_z_rows), dtype=torch.long),
            ),
        )

    def to_client(
            self,
            nmr_input: NmrInput,
            *,
            smiles: str | None = None,
    ) -> Client1HNmrInput:
        """Convert a one-row model tensor batch back into semantic NMR data."""

        Require(isinstance(nmr_input, NmrInput)) | TypeError(
            f"{self.__class__.__name__}: expected NmrInput, "
            f"but {_describe_value(nmr_input) = }",
        )

        peak_mask = nmr_input.peak_mask.detach().cpu()

        Require(tuple(peak_mask.shape)[0] == 1) | ValueError(
            f"{self.__class__.__name__}: expected one input row, "
            f"but {tuple(peak_mask.shape) = }",
        )

        # Client records contain represented peaks only. Padding rows do not
        # participate in checks that apply to the whole spectrum.
        peak_ids = peak_mask[0].nonzero(as_tuple=False).flatten()

        Require(bool(peak_ids.numel())) | ValueError(
            f"{self.__class__.__name__}: expected at least one represented peak",
        )

        peaks = nmr_input.peaks
        shift_lo = peaks.shift_lo.detach().cpu()
        shift_hi = peaks.shift_hi.detach().cpu()
        integral = peaks.integral.detach().cpu()
        j_vals = peaks.j_vals.detach().cpu()
        mult_ids = peaks.mult_ids.detach().cpu()
        mhz = peaks.mhz.detach().cpu()[0, peak_ids, 0]
        nuc_ids = peaks.nuc_ids.detach().cpu()[0, peak_ids]
        solvent_ids = peaks.solvent_ids.detach().cpu()[0, peak_ids]

        Require(bool((mhz == mhz[0]).all().item())) | ValueError(
            f"{self.__class__.__name__}: expected one spectrum-wide mhz",
        )

        Require(bool((nuc_ids == self.proton_nucleus_id).all().item())) | ValueError(
            f"{self.__class__.__name__}: expected model-local 1H id, "
            f"but {nuc_ids = }, {self.proton_nucleus_id = }",
        )

        Require(bool((solvent_ids == solvent_ids[0]).all().item())) | ValueError(
            f"{self.__class__.__name__}: expected one spectrum-wide {solvent_ids = }",
        )

        formula = nmr_input.atom_formula
        formula_batch = formula.batch.detach().cpu()

        Require(bool((formula_batch == 0).all().item())) | ValueError(
            f"{self.__class__.__name__}: expected formula atoms rebased to one client row",
        )

        atom_counts = _atom_counts_from_z_rows(
            [
                int(atom_z)
                for atom_z in formula.atom_z.detach().cpu().tolist()
            ],
        )

        solvent = self.solvent_vocabulary.value_for(int(solvent_ids[0].item()))

        Require(type(solvent) is str) | ValueError(
            f"{self.__class__.__name__}: solvent id resolved to null, "
            f"but solvent is required for client inference",
        )

        return Client1HNmrInput(
            smiles=smiles,
            atom_counts=atom_counts,
            solvent=solvent,
            mhz=float(mhz[0].item()),
            peaks=[
                Client1HNmrPeak(
                    shift_lo=float(shift_lo[0, idx, 0].item()),
                    shift_hi=float(shift_hi[0, idx, 0].item()),
                    integral=float(integral[0, idx, 0].item()),
                    j_vals=[
                        float(value)
                        for value in j_vals[0, idx].tolist()
                    ],
                    multiplicity=self.multiplicity_vocabulary.value_for(
                        int(mult_ids[0, idx].item()),
                    ),
                )
                for idx in peak_ids.tolist()
            ],
        )


@dataclass(frozen=True, slots=True)
class GeneratedCandidate:
    """
    One candidate returned by Hugging Face generation.

    `token_ids` are the generated IDs after BOS. `tokens` are the visible
    GRIMACE tokens after `OutputTokenContract` removes control tokens and the
    tail after EOS. `text` is their direct concatenation and may be invalid
    chemistry.
    """

    token_ids: list[int]
    tokens: list[str]
    text: str


@dataclass(frozen=True, slots=True)
class GenerationOutput:
    """Candidates together with the branch and decoding settings used."""

    branch: str
    decode: DecodeConfig
    candidates: list[GeneratedCandidate]


def gnn_batch_from_smiles(*, smiles_input: SmilesInput, cfg) -> dict[str, Any]:
    """
    Build a one-row GNN batch from a SMILES input.

    `preprocess_view` selects the configured molecule-preprocessing policy.
    Hydrogen handling, GRIMACE flags, and atom limits are configuration-owned,
    so this function reads them from the resolved config.
    """

    available_views = tuple(cfg.dataset.views.keys())

    Require(smiles_input.preprocess_view in cfg.dataset.views) | KeyError(
        f"gnn_batch_from_smiles: SmilesInput.preprocess_view must name a "
        f"configured dataset view, but {smiles_input.preprocess_view = }, "
        f"{available_views = }",
    )

    policy = MoleculePreprocessPolicy.from_config(
        cfg.dataset.views[smiles_input.preprocess_view].transforms.preprocess_mol,
    )

    preprocessed_mol = policy.preprocessed_mol_from_smiles(smiles_input.smiles)
    pyg_data = pyg_batch_from_preprocessed_mols([preprocessed_mol])

    return {
        "pyg_data": pyg_data,
        "atom_formula": {
            "atom_z": pyg_data.atom_z,
            "batch": pyg_data.batch,
        },
        "smiles": [smiles_input.smiles],
        "size": 1,
        "nominal_size": 1,
    }


def token_contract_from_run_config(cfg) -> OutputTokenContract:
    """Build the decoder token contract selected by the run config."""

    return OutputTokenContract.of(**cfg.objective.token_contract)


def _cuda_devices_for_fork(device: torch.device) -> list[int]:
    """Return the CUDA devices whose RNG state seeded inference may change."""

    if device.type != "cuda":
        return []

    if device.index is not None:
        return [int(device.index)]

    return [torch.cuda.current_device()]


@contextmanager
def _seeded_torch_rng(*, seed: int | None, device: torch.device) -> Iterator[None]:
    """
    Isolate Torch randomness used by one public inference call.

    Torch generators are process-global. Seeded inference must therefore be
    serialized with other Torch RNG users in the same process.
    """

    Require((seed is None) or (type(seed) is int)) | TypeError(
        f"_seeded_torch_rng: expected None or plain int seed, "
        f"but {_describe_value(seed) = }",
    )

    if seed is None:
        yield
        return

    Require(device.type in { "cpu", "cuda" }) | ValueError(
        f"_seeded_torch_rng: cannot scope RNG for {device = }",
    )

    with torch.random.fork_rng(devices=_cuda_devices_for_fork(device)):
        # Seed only generators whose state this scope restores. Calling
        # `torch.manual_seed` would also affect CUDA devices outside this slot.
        torch.random.default_generator.manual_seed(seed)

        if device.type == "cuda":
            with torch.cuda.device(device):
                torch.cuda.manual_seed(seed)

        yield


def _load_model_state(
        *,
        model: SkyTowerModel,
        model_state: Mapping[str, Any],
        ckpt_path: Path,
) -> None:
    """Validate config-owned normalization before loading checkpoint weights."""

    normalizer_prefix = "nmr_encoder.nmr_numeric_normalizer."

    model.nmr_encoder.nmr_numeric_normalizer.require_matching_checkpoint_buffers(
        {
            key.removeprefix(normalizer_prefix): value
            for key, value in model_state.items()
            if key.startswith(normalizer_prefix)
        },
        source=ckpt_path,
    )

    model.load_state_dict(model_state, strict=True)


@dataclass(frozen=True, slots=True)
class InferenceResources:
    """
    Model and immutable artifacts shared by both inference branches.

    This class loads the checkpoint, config, tokenizer, and NMR vocabularies,
    then checks their local capacity constraints. Matching tensor shapes do not
    prove that token and category meanings come from the same release. The GNN
    and NMR frontends assemble their branch-specific inputs over these shared
    resources.
    """

    cfg: Any
    model: SkyTowerModel
    tokenizer: FromInventoryTokenizer
    token_contract: OutputTokenContract
    client_nmr_codec: Client1HNmrCodec
    device: torch.device

    @classmethod
    def from_checkpoint(
            cls,
            *,
            ckpt_path: str | Path,
            config_path: str | Path,
            tokenizer_inventory_path: str | Path,
            nmr_vocab_dir: str | Path,
            device: str | torch.device,
    ) -> InferenceResources:
        """
        Load a checkpoint with its resolved run config and artifacts.

        The config is required because the checkpoint does not define the model
        architecture or molecule-preprocessing policy. The tokenizer inventory
        supplies visible GRIMACE text, and the NMR vocabulary directory supplies
        category labels and model IDs; neither is stored in checkpoint weights.
        """

        ckpt_path = Path(ckpt_path)
        config_path = Path(config_path)
        tokenizer_inventory_path = Path(tokenizer_inventory_path)
        nmr_vocab_dir = Path(nmr_vocab_dir)
        class_name = cls.__name__

        Require(ckpt_path.is_file()) | FileNotFoundError(
            f"{class_name}: expected checkpoint file, but {ckpt_path = }",
        )

        Require(config_path.is_file()) | FileNotFoundError(
            f"{class_name}: expected resolved run config file, but {config_path = }",
        )

        Require(tokenizer_inventory_path.is_file()) | FileNotFoundError(
            f"{class_name}: expected GRIMACE tokenizer inventory file, "
            f"but {tokenizer_inventory_path = }",
        )

        cfg = OmegaConf.load(config_path)

        client_nmr_codec = Client1HNmrCodec.from_dir(
            nmr_vocab_dir,
            proton_nucleus_id=cfg.nmr_selection.model_nuc_id_by_label["1H"],
        )

        device = torch.device(device)
        model = SkyTowerModel(cfg.model)

        payload = torch.load(
            ckpt_path,
            map_location="cpu",
            # This boundary needs only the model state dict. Restrict unpickling
            # to PyTorch's allowlist instead of permitting arbitrary globals.
            weights_only=True,
        )

        Require(isinstance(payload, dict)) | TypeError(
            f"{class_name}: expected training-engine checkpoint dict, "
            f"but {_describe_value(payload) = }, {ckpt_path = }",
        )

        Require("model" in payload) | KeyError(
            f"{class_name}: expected checkpoint key 'model', but "
            f"{list(payload.keys()) = }, {ckpt_path = }",
        )

        model_state = payload["model"]

        Require(isinstance(model_state, Mapping)) | TypeError(
            f"{class_name}: expected checkpoint['model'] to be a state-dict "
            f"mapping, but {_describe_value(model_state) = }, {ckpt_path = }",
        )

        _load_model_state(model=model, model_state=model_state, ckpt_path=ckpt_path)
        model = model.to(device).eval()

        tokenizer = tokenizer_from_inventory_json(tokenizer_inventory_path)

        # These checks prevent out-of-range embedding access. The caller still
        # owns pairing the checkpoint with the exact ordered vocabularies used
        # for training; tensor shapes cannot prove that pairing.
        Require(
            len(client_nmr_codec.multiplicity_vocabulary) <=
            model.nmr_encoder.multiplicity_embedding.num_embeddings,
        ) | ValueError(
            f"{class_name}: multiplicity vocabulary exceeds checkpoint embedding capacity, "
            f"but {len(client_nmr_codec.multiplicity_vocabulary) = }, "
            f"capacity = {model.nmr_encoder.multiplicity_embedding.num_embeddings}",
        )

        Require(
            len(client_nmr_codec.solvent_vocabulary) <=
            model.nmr_encoder.solvent_embedding.num_embeddings,
        ) | ValueError(
            f"{class_name}: solvent vocabulary exceeds checkpoint embedding capacity, "
            f"but {len(client_nmr_codec.solvent_vocabulary) = }, "
            f"capacity = {model.nmr_encoder.solvent_embedding.num_embeddings}",
        )

        Require(
            client_nmr_codec.proton_nucleus_id <
            model.nmr_encoder.nucleus_embedding.num_embeddings,
        ) | ValueError(
            f"{class_name}: proton nucleus id exceeds checkpoint embedding capacity, "
            f"but {client_nmr_codec.proton_nucleus_id = }, "
            f"capacity = {model.nmr_encoder.nucleus_embedding.num_embeddings}",
        )

        return cls(
            cfg=cfg,
            model=model,
            tokenizer=tokenizer,
            token_contract=token_contract_from_run_config(cfg),
            client_nmr_codec=client_nmr_codec,
            device=device,
        )


class _MoleculeGenerator:
    """Generate molecules from an already encoded branch."""

    def __init__(self, resources: InferenceResources) -> None:
        self.resources = resources

    def generate(
            self,
            encoding: EncodedBranch,
            *,
            branch: str,
            decode: DecodeConfig,
    ) -> GenerationOutput:
        """Generate candidates and decode their visible GRIMACE tokens."""

        input_ids = torch.tensor(
            [[self.resources.token_contract.special.bos_token_id]],
            device=self.resources.device,
            dtype=torch.long,
        )

        attention_mask = torch.ones_like(input_ids, dtype=torch.bool)

        encoder_hidden_states = self.resources.model.decoder_sources(encoding)

        source_shapes = {
            name: tuple(source.shape)
            for (name, source) in encoder_hidden_states.items()
        }

        batch_sizes = { shape[0] for shape in source_shapes.values() }

        Require(batch_sizes == { 1 }) | ValueError(
            f"{self.__class__.__name__}: expected decoder sources for exactly "
            f"one encoded input, but {source_shapes = }",
        )

        # Hugging Face uses `top_k=0` to disable top-k filtering. The public
        # config uses `None`, which makes the disabled state clearer to callers.
        top_k = 0 if decode.top_k is None else decode.top_k

        def generate_sequences() -> torch.Tensor:
            return self.resources.model.decoder.generate(
                input_ids=input_ids,
                attention_mask=attention_mask,
                encoder_hidden_states=encoder_hidden_states,
                max_new_tokens=decode.max_new_tokens,
                min_new_tokens=decode.min_new_tokens,
                num_beams=decode.num_beams,
                do_sample=decode.do_sample,
                top_k=top_k,
                top_p=decode.top_p,
                temperature=decode.temperature,
                num_return_sequences=decode.num_return_sequences,
                logits_processor=self.resources.token_contract.build_logits_processor(),
                pad_token_id=self.resources.token_contract.special.pad_token_id,
                eos_token_id=self.resources.token_contract.special.eos_token_id,
                use_cache=decode.use_cache,
            )

        sequences = generate_sequences()

        return GenerationOutput(
            branch=branch,
            decode=decode,
            candidates=[
                self._decode_candidate(sequence)
                for sequence in sequences
            ],
        )

    def _decode_candidate(self, sequence: torch.Tensor) -> GeneratedCandidate:
        """Remove control tokens and return the visible GRIMACE token stream."""

        token_contract = self.resources.token_contract
        generated = sequence.detach().cpu()[1:]
        token_ids = [int(token_id) for token_id in generated.tolist()]

        tokens = token_contract.visible_token_texts(self.resources.tokenizer, generated)

        return GeneratedCandidate(
            token_ids=token_ids,
            tokens=tokens,
            text="".join(tokens),
        )


class GnnInference:
    """Run inference from molecule graphs through the GNN branch."""

    def __init__(self, *, resources: InferenceResources, generator: _MoleculeGenerator) -> None:
        self.resources = resources
        self.generator = generator

    def generate_from_smiles(
            self,
            smiles_input: SmilesInput,
            *,
            decode: DecodeConfig = DecodeConfig(),
            seed: int | None = None,
    ) -> GenerationOutput:
        """Generate candidates from one SMILES input through the GNN branch."""

        with _seeded_torch_rng(seed=seed, device=self.resources.device):
            batch = gnn_batch_from_smiles(
                smiles_input=smiles_input,
                cfg=self.resources.cfg,
            )

            batch = move_to_device(
                batch,
                device=self.resources.device,
                non_blocking=False,
            )

            with torch.inference_mode():
                encoding = self.resources.model.encode_gnn(batch["pyg_data"])

                return self.generator.generate(
                    encoding,
                    branch="gnn",
                    decode=decode,
                )


class NmrInference:
    """Run inference from model-ready NMR and formula tensors."""

    def __init__(self, *, resources: InferenceResources, generator: _MoleculeGenerator) -> None:
        self.resources = resources
        self.generator = generator

    @torch.inference_mode()
    def encode(self, nmr_input: NmrInput) -> EncodedBranch:
        """Encode one model-ready NMR input for decoder-side consumers."""

        batch = move_to_device(
            data={
                "nmr": nmr_input.peaks.as_model_mapping(),
                "nmr_mask": nmr_input.peak_mask,
                "atom_formula": nmr_input.atom_formula.as_model_mapping(),
            },
            device=self.resources.device,
            non_blocking=False,
        )

        return self.resources.model.encode_nmr(
            nmr=batch["nmr"],
            nmr_mask=batch["nmr_mask"],
            atom_formula=batch["atom_formula"],
        )

    def generate_from_nmr(
            self,
            nmr_input: NmrInput,
            *,
            decode: DecodeConfig = DecodeConfig(),
            seed: int | None = None,
    ) -> GenerationOutput:
        """
        Generate candidates from model-ready NMR and formula tensors.

        `atom_formula` is required because the NMR branch initializes atom
        prototypes before assigning peaks to atoms. Peaks alone do not define
        those prototypes.
        """

        with _seeded_torch_rng(seed=seed, device=self.resources.device):
            with torch.inference_mode():
                encoding = self.encode(nmr_input)

                return self.generator.generate(
                    encoding,
                    branch="nmr",
                    decode=decode,
                )


@dataclass(frozen=True, slots=True)
class MoleculeInference:
    """
    Inference facade exposing named GNN and NMR frontends.

    Seeded calls must not overlap other Torch RNG users in the same process.
    """

    resources: InferenceResources
    gnn: GnnInference
    nmr: NmrInference

    @classmethod
    def from_checkpoint(
            cls,
            *,
            ckpt_path: str | Path,
            config_path: str | Path,
            tokenizer_inventory_path: str | Path,
            nmr_vocab_dir: str | Path,
            device: str | torch.device,
    ) -> MoleculeInference:
        """Load checkpoint resources and compose the branch frontends."""

        return compose_molecule_inference(
            InferenceResources.from_checkpoint(
                ckpt_path=ckpt_path,
                config_path=config_path,
                tokenizer_inventory_path=tokenizer_inventory_path,
                nmr_vocab_dir=nmr_vocab_dir,
                device=device,
            ),
        )

    def generate_from_smiles(
            self,
            smiles_input: SmilesInput,
            *,
            decode: DecodeConfig = DecodeConfig(),
            seed: int | None = None,
    ) -> GenerationOutput:
        """Generate candidates through the GNN branch."""

        return self.gnn.generate_from_smiles(
            smiles_input=smiles_input,
            decode=decode,
            seed=seed,
        )

    def generate_from_nmr(
            self,
            nmr_input: Client1HNmrInput,
            *,
            decode: DecodeConfig = DecodeConfig(),
            seed: int | None = None,
    ) -> GenerationOutput:
        """Convert one semantic 1H NMR record and use the NMR branch."""

        return self.nmr.generate_from_nmr(
            nmr_input=self.resources.client_nmr_codec.to_model(nmr_input),
            decode=decode,
            seed=seed,
        )


def compose_molecule_inference(resources: InferenceResources) -> MoleculeInference:
    """Connect shared resources to both branch frontends and the decoder."""

    generator = _MoleculeGenerator(resources)

    return MoleculeInference(
        resources=resources,
        gnn=GnnInference(resources=resources, generator=generator),
        nmr=NmrInference(resources=resources, generator=generator),
    )
