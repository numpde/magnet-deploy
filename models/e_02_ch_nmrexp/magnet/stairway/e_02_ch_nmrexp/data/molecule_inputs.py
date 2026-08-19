"""
Model-facing molecule input assembly.

The pre-memo molecule payload is intentionally compact: graph arrays are NumPy
arrays with storage dtypes chosen for cache size. This module is the explicit
boundary where that payload becomes PyG data with the dtypes expected by PyG
and by the model's first projections.
"""

from __future__ import annotations

import torch
from torch_geometric.data import Batch, Data

from magnet.stairway.e_02_ch_nmrexp.data.molecule_graph import ATOM_IDENTITY_FIELD_NAMES
from magnet.stairway.e_02_ch_nmrexp.data.transform_preprocess_mol import PreprocessedMol


def pyg_data_from_preprocessed_mol(mol: PreprocessedMol) -> Data:
    """Convert one cached molecule payload into one PyG `Data` object.

    Args:
        mol: Deterministic molecule payload produced before memoization.

    Returns:
        PyG graph with index tensors widened to `torch.long` and feature
        tensors widened to `torch.float32`.
    """

    graph = mol.graph

    # Pre-memo graph payloads are compact. This is the first PyG/model boundary,
    # so each field widens exactly once to the dtype required by its consumer.
    identity = {
        name: torch.from_numpy(graph[name]).to(dtype=torch.long)
        for name in ATOM_IDENTITY_FIELD_NAMES
    }

    return Data(
        # Node and edge features feed `nn.Linear` projections. Keep the module
        # boundary fp32; AMP can still select lower-precision kernels on GPU.
        x=torch.from_numpy(graph["x"]).to(dtype=torch.float32),

        # PyG message-passing kernels treat `edge_index` as tensor indices.
        # PyTorch indexing/scatter convention is int64 (`torch.long`).
        edge_index=torch.from_numpy(graph["edge_index"]).to(dtype=torch.long),

        edge_attr=torch.from_numpy(graph["edge_attr"]).to(dtype=torch.float32),

        # Atom identity tensors index candidate embeddings downstream.
        **identity,
    )


def pyg_batch_from_preprocessed_mols(mols: list[PreprocessedMol]) -> Batch:
    """Collate cached molecule payloads into the graph view consumed by models."""

    return Batch.from_data_list([pyg_data_from_preprocessed_mol(mol) for mol in mols])
