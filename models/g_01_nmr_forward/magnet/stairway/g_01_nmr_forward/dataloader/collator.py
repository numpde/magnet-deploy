"""Join molecule graphs and ragged source spectra at the model boundary.

Provenance: follows the repo's PyG graph-batch convention and G's ragged
SpectrumTarget payload.
Adaptation: passes the vocabulary-resolved exact-'s' mask beside each
source-derived, sorted, zero-padded H J array; C-only batches need no
multiplicity vocabulary. Following E02's CPU sparse supervision indices,
prepare nucleus row counts and label indices before device transfer so
forward/loss selection needs no GPU boolean compaction or scalar readback.
"""

from __future__ import annotations

import torch
from torch_geometric.data import Batch, Data

from magnet.stairway.g_01_nmr_forward.data.targets import SpectrumTarget
from magnet.stairway.g_01_nmr_forward.data.transform_select import ForwardSample


def _graph_data(sample: ForwardSample) -> Data:
    graph = sample.graph
    return Data(
        x=torch.from_numpy(graph["x"]).float(),
        edge_index=torch.from_numpy(graph["edge_index"]).long(),
        edge_attr=torch.from_numpy(graph["edge_attr"]).float(),
        atom_z=torch.from_numpy(graph["atom_z"]).long(),
        atom_isotope=torch.from_numpy(graph["atom_isotope"]).long(),
    )


def _target_payload(target: SpectrumTarget, *, s_mult_id: int | None) -> dict:
    payload = {
        "shift_lo": torch.from_numpy(target.shift_lo),
        "shift_hi": torch.from_numpy(target.shift_hi),
        "shifts": torch.from_numpy(target.shifts),
        "integrals": (
            torch.from_numpy(target.integrals) if target.integrals is not None else None
        ),
        "j_vals": torch.from_numpy(target.j_vals) if target.j_vals is not None else None,
        "mult_ids": torch.from_numpy(target.mult_ids) if target.mult_ids is not None else None,
        "is_exact_s": torch.from_numpy(target.mult_ids == s_mult_id) if target.mult_ids is not None else None,
        "source_entry_index": target.source_entry_index,
        "solvent_id": target.solvent_id,
    }
    if target.j_vals is not None:
        counts = (payload["j_vals"] > 0).sum(dim=1)
        exact_s = payload["is_exact_s"]
        payload.update({
            "j_counts": counts,
            "j_value_indices": ((counts > 0) & ~exact_s).nonzero(as_tuple=True)[0],
            "j_count_indices": ((counts > 0) ^ exact_s).nonzero(as_tuple=True)[0],
            "mult_indices": (payload["mult_ids"] > 0).nonzero(as_tuple=True)[0],
        })
    return payload


def nucleus_layout(graph: Batch, *, h_solvent_ids: torch.Tensor, c_solvent_ids: torch.Tensor) -> dict:
    """Prepare ordered CPU node indices and Python per-graph row counts.

    Shared by collation and single-molecule inference. Only requested nuclei
    emit rows; H isotopes 0/1 and all carbon atoms retain PyG node order.
    Counts include zero sections and survive device transfer as host integers.
    """
    layout = {}
    for nucleus, atom_mask, solvent_ids in (
        ("h", (graph.atom_z == 1) & ((graph.atom_isotope == 0) | (graph.atom_isotope == 1)), h_solvent_ids),
        ("c", graph.atom_z == 6, c_solvent_ids),
    ):
        indices = (atom_mask & (solvent_ids[graph.batch] >= 0)).nonzero(as_tuple=True)[0]
        graph_ids = graph.batch.index_select(0, indices)
        layout[f"{nucleus}_node_indices"] = indices
        layout[f"{nucleus}_atom_counts"] = tuple(torch.bincount(graph_ids, minlength=graph.num_graphs).tolist())
    return layout


def collate_fn(samples: list[ForwardSample], *, h_source_id: int, c_source_id: int, s_mult_id: int | None) -> dict:
    """Return PyG graph plus one optional target per molecule and nucleus."""

    selected = [{target.nuc_id: target for target in sample.targets} for sample in samples]
    h_targets = [row.get(h_source_id) for row in selected]
    c_targets = [row.get(c_source_id) for row in selected]

    graph = Batch.from_data_list([_graph_data(sample) for sample in samples])
    h_solvent_ids = torch.tensor([target.solvent_id if target is not None else -1 for target in h_targets], dtype=torch.long)
    c_solvent_ids = torch.tensor([target.solvent_id if target is not None else -1 for target in c_targets], dtype=torch.long)

    return {
        "size": len(samples),
        "smiles": [sample.smiles for sample in samples],
        "pyg_data": graph,
        "h_solvent_ids": h_solvent_ids,
        "c_solvent_ids": c_solvent_ids,
        **nucleus_layout(graph, h_solvent_ids=h_solvent_ids, c_solvent_ids=c_solvent_ids),
        "h_targets": [_target_payload(target, s_mult_id=s_mult_id) if target is not None else None for target in h_targets],
        "c_targets": [_target_payload(target, s_mult_id=s_mult_id) if target is not None else None for target in c_targets],
    }
