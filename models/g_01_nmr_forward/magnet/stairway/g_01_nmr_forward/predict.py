"""Checkpoint-backed atom-stick NMR prediction for one molecular graph.

Provenance: uses G's graph builder, collator graph conversion, strict checkpoint
reload, and E02's loaded-inference lifecycle.
Adaptation: returns eight sorted candidate J values plus probabilities for
0..8 *reported* values per H atom; it does not infer coupling partners or
select a hard count. H/C solvent requests remain independent.
Uses the collator's CPU nucleus layout for both model row selection and
returned atom indices, so the two cannot disagree on isotope/solvent support.
An H-capable boot loads multiplicity labels up front; the one-shot C-only
adapter deliberately does not depend on that vocabulary.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from pathlib import Path

import torch
from omegaconf import DictConfig, OmegaConf
from rdkit import Chem
from torch_geometric.data import Batch

from magnet import PATHS
from magnet.engine.device_batches import move_to_device
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet.stairway.g_01_nmr_forward.data.molecules import (
    UnparseableG01SmilesError, UnsupportedG01BondTypeError,
    UnsupportedG01FeatureError, UnsupportedG01RadicalError, graph_from_molecule, project_molecule,
)
from magnet.stairway.g_01_nmr_forward.data.transform_select import ForwardSample
from magnet.stairway.g_01_nmr_forward.dataloader.collator import _graph_data, nucleus_layout
from magnet.stairway.g_01_nmr_forward.model.model import ForwardModel
from magnet.utils.misc import Require


class ModelInputRejected(ValueError):
    """Caller input cannot be represented by the loaded inference contract."""


@dataclass(frozen=True, slots=True)
class ForwardResult:
    """Atom-indexed model projections learned from unassigned source peaks.

    For a source peak with k reported values, only the first k sorted
    candidates receive value supervision through the shift-assignment plan.
    Count probabilities are uncalibrated; trailing candidates are not couplings.

    In projected_atom_mapped_cxsmiles, map i + 1 identifies result atom index i.
    Maps replace caller-supplied maps and identify only this projected result,
    not original input indices or cross-request identities. Clients need a
    CXSMILES-aware, H-preserving parser; reparsed atom order is not the authority.
    Enhanced stereo is retained, but unrelated input annotations are omitted.
    The model graph does not encode enhanced-stereo group membership.
    """

    projected_atom_mapped_cxsmiles: str
    h_atom_indices: tuple[int, ...]
    h_shifts_ppm: tuple[float, ...]
    h_reported_j_candidates_hz: tuple[tuple[float, ...], ...]
    h_reported_j_count_probabilities: tuple[tuple[float, ...], ...]
    h_multiplicity: tuple[str, ...]
    c_atom_indices: tuple[int, ...]
    c_shifts_ppm: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class ForwardInference:
    """Loaded model and resource snapshot for repeated molecular predictions."""

    model: ForwardModel
    device: torch.device
    hydrogen_view: str
    max_graph_atoms: int
    solvent_ids: dict[str, int]
    mult_labels: tuple[str, ...] | None

    @classmethod
    def from_checkpoint(
            cls,
            *,
            checkpoint_path: Path,
            config: DictConfig,
            device: str | torch.device,
            enable_hydrogen: bool = True,
    ) -> ForwardInference:
        """Load a trusted checkpoint and the resources that interpret its heads.

        H-capable boots require all H labels before serving. An explicitly
        C-only boot ignores that file and rejects later H requests.
        """
        Require(type(enable_hydrogen) is bool) | TypeError(
            f"ForwardInference: cannot load prediction model: enable_hydrogen must be a boolean; "
            f"received type={type(enable_hydrogen).__name__}.",
        )
        hydrogen_view = config.data.graph_hydrogen_view
        Require(type(hydrogen_view) is str) | TypeError(
            f"ForwardInference: cannot load prediction model: graph_hydrogen_view must be a "
            f"built-in string (str); received type={type(hydrogen_view).__name__}.",
        )
        Require(hydrogen_view in {"explicit", "implicit"}) | ValueError(
            "ForwardInference: cannot load prediction model: graph_hydrogen_view must be "
            "'explicit' or 'implicit'.",
        )
        max_graph_atoms = config.data.max_graph_atoms
        Require(type(max_graph_atoms) is int) | TypeError(
            f"ForwardInference: cannot load prediction model: max_graph_atoms must be a "
            f"positive built-in integer (int); received type={type(max_graph_atoms).__name__}.",
        )
        Require(max_graph_atoms > 0) | ValueError(
            f"ForwardInference: cannot load prediction model: {max_graph_atoms=} "
            f"must allow at least one graph atom.",
        )

        model = ForwardModel(config.model)
        solvent_path = PATHS.DATASETS / config.data.solvent_vocab
        solvent_ids = json.loads(solvent_path.read_text())["label_to_id"]
        Require(type(solvent_ids) is dict) | TypeError(
            f"ForwardInference: {solvent_path=} must contain a label_to_id mapping",
        )
        for label, solvent_id in solvent_ids.items():
            Require(type(label) is str and type(solvent_id) is int) | TypeError(
                f"ForwardInference: {solvent_path=} requires string labels and integer IDs",
            )
            Require(0 <= solvent_id < config.model.solvent_vocab_size) | ValueError(
                f"ForwardInference: {solvent_path=} {solvent_id=} is outside the solvent embedding; "
                f"{config.model.solvent_vocab_size=}",
            )
        Require(bool(solvent_ids.keys() - {"mixed", "not_known"})) | ValueError(
            f"ForwardInference: {solvent_path=} contains no known single solvent",
        )

        mult_labels = None
        if enable_hydrogen:
            mult_path = PATHS.DATASETS / config.data.mult_vocab
            labels = json.loads(mult_path.read_text())["id_to_label"]
            Require(type(labels) is list) | TypeError(
                f"ForwardInference: {mult_path=} must contain an id_to_label list",
            )
            Require((len(labels) == config.model.mult_vocab_size) and (len(labels) >= 2)) | ValueError(
                f"ForwardInference: {mult_path=} {len(labels)=} must match "
                f"{config.model.mult_vocab_size=} and include a predicted class",
            )
            # ID zero is reserved (null in the release); logits cover only IDs 1 onward.
            mult_labels = tuple(labels[1:])
            Require(all(type(label) is str for label in mult_labels)) | TypeError(
                f"ForwardInference: {mult_path=} predicted multiplicity labels must be strings",
            )

        payload = torch.load(checkpoint_path, map_location="cpu", weights_only=False)
        model.load_state_dict(payload["model"], strict=True)
        device = torch.device(device)
        return cls(
            model=model.to(device).eval(), device=device, hydrogen_view=hydrogen_view,
            max_graph_atoms=max_graph_atoms, solvent_ids=solvent_ids, mult_labels=mult_labels,
        )

    def predict(self, value: ForwardInput) -> ForwardResult:
        """Predict requested heads without reloading resources or checkpoint state.

        Caller rejection leaves the loaded model reusable. Unrelated encoding
        and model failures, including non-finite output, propagate as execution failures.
        """
        if (value.h_solvent is not None) and (self.mult_labels is None):
            raise ModelInputRejected("ForwardInference: cannot predict hydrogen: this loaded instance is C-only.")
        for name, solvent in (("h_solvent", value.h_solvent), ("c_solvent", value.c_solvent)):
            if (solvent is not None) and (solvent not in self.solvent_ids or solvent in {"mixed", "not_known"}):
                raise ModelInputRejected(
                    f"ForwardInference: cannot predict: {name} does not identify a supported single solvent. "
                    f"Use an exact label from the loaded solvent vocabulary; 'mixed' and 'not_known' are excluded.",
                )

        try:
            molecule = project_molecule(value.smiles, hydrogen_view=self.hydrogen_view)
            graph_atoms = molecule.GetNumAtoms()
            if graph_atoms > self.max_graph_atoms:
                raise ModelInputRejected(
                    f"ForwardInference: cannot predict: {graph_atoms=} exceeds "
                    f"{self.max_graph_atoms=} after hydrogen projection.",
                )
            graph = graph_from_molecule(molecule, smiles=value.smiles)
        except (
            UnparseableG01SmilesError, UnsupportedG01BondTypeError,
            UnsupportedG01RadicalError, UnsupportedG01FeatureError,
        ) as exc:
            raise ModelInputRejected(
                "ForwardInference: cannot predict: the molecular input could not be projected or encoded for this model.",
            ) from exc
        sample = ForwardSample(smiles=value.smiles, graph=graph, targets=())
        batch = {
            "size": 1,
            "pyg_data": Batch.from_data_list([_graph_data(sample)]),
            "h_solvent_ids": torch.tensor([self.solvent_ids[value.h_solvent] if value.h_solvent is not None else -1]),
            "c_solvent_ids": torch.tensor([self.solvent_ids[value.c_solvent] if value.c_solvent is not None else -1]),
        }
        batch.update(nucleus_layout(
            batch["pyg_data"], h_solvent_ids=batch["h_solvent_ids"], c_solvent_ids=batch["c_solvent_ids"],
        ))
        h_indices, c_indices = batch["h_node_indices"], batch["c_node_indices"]
        if (value.h_solvent is not None) and (len(h_indices) == 0):
            raise ModelInputRejected(
                "ForwardInference: cannot predict hydrogen: after hydrogen projection there are no eligible 1H atoms.",
            )
        if (value.c_solvent is not None) and (len(c_indices) == 0):
            raise ModelInputRejected(
                "ForwardInference: cannot predict carbon: after hydrogen projection there are no carbon atoms.",
            )

        with torch.no_grad():
            pred = self.model(move_to_device(batch, device=self.device))

        # Check floating heads before argmax or softmax can hide their numerical state.
        for field in fields(pred):
            tensor = getattr(pred, field.name)
            if tensor.is_floating_point() and not torch.isfinite(tensor).all():
                raise ValueError(
                    f"ForwardInference: cannot return prediction: model field {field.name} "
                    f"contains non-finite values.",
                )

        h_multiplicity = ()
        if value.h_solvent is not None:
            h_multiplicity = tuple(self.mult_labels[int(index)] for index in pred.h_mult_logits.argmax(dim=1).cpu())

        mapped_molecule = Chem.Mol(molecule)
        for atom in mapped_molecule.GetAtoms():
            atom.SetAtomMapNum(atom.GetIdx() + 1)
        write_params = Chem.SmilesWriteParams()
        write_params.canonical = True
        write_params.doIsomericSmiles = True

        return ForwardResult(
            # Emit chemical stereo groups, not caller labels, properties or coordinates.
            projected_atom_mapped_cxsmiles=Chem.MolToCXSmiles(
                mapped_molecule, write_params, Chem.CXSmilesFields.CX_ENHANCEDSTEREO,
            ),
            h_atom_indices=tuple(map(int, h_indices)) if value.h_solvent is not None else (),
            h_shifts_ppm=tuple(map(float, pred.h_shifts.cpu())),
            h_reported_j_candidates_hz=tuple(
                tuple(map(float, values)) for values in pred.h_j_values.sort(dim=1, descending=True).values.cpu()
            ),
            h_reported_j_count_probabilities=tuple(
                tuple(map(float, values)) for values in pred.h_j_count_logits.softmax(dim=1).cpu()
            ),
            h_multiplicity=h_multiplicity,
            c_atom_indices=tuple(map(int, c_indices)) if value.c_solvent is not None else (),
            c_shifts_ppm=tuple(map(float, pred.c_shifts.cpu())),
        )


def predict_one(
        run_dir: Path,
        checkpoint_path: Path,
        value: ForwardInput,
        *,
        device: torch.device = torch.device("cpu"),
) -> ForwardResult:
    """Reload resources for one request; C-only calls need no H vocabulary.

    Target mode records supervision, not head availability. This adapter boots
    before loaded-model admission; field shape and the requested-nucleus rule
    are already validated by ForwardInput construction. Use ForwardInference
    to reuse one boot.
    """
    inference = ForwardInference.from_checkpoint(
        checkpoint_path=checkpoint_path, config=OmegaConf.load(run_dir / "config.yaml"),
        device=device, enable_hydrogen=value.h_solvent is not None,
    )
    return inference.predict(value)
