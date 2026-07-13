"""
Model-facing molecule input assembly.

The pre-memo molecule payload is intentionally compact: graph arrays are NumPy
arrays with storage dtypes chosen for cache size. This module is the explicit
boundary where that payload becomes PyG data with the dtypes expected by PyG
and by the model's first projections.
"""

from __future__ import annotations

import numpy as np
import torch
from torch_geometric.data import Batch, Data

from magnet.stairway.e_01_jvae_nmrexp.data.transform_preprocess_mol import PreprocessedMol
from magnet.utils.misc import Require


def pyg_data_from_preprocessed_mol(mol: PreprocessedMol) -> Data:
    """Convert one cached molecule payload into one PyG `Data` row.

    Args:
        mol: Deterministic molecule payload produced before memoization.

    Returns:
        PyG graph row with index tensors widened to `torch.long` and feature
        tensors widened to `torch.float32`.
    """

    graph = mol.graph

    if __debug__:
        Require(set(graph) == { "x", "edge_index", "edge_attr", "atom_z" }) | KeyError

        Require(graph["x"].dtype == np.float16) | TypeError
        Require(graph["edge_index"].dtype == np.int16) | TypeError
        Require(graph["edge_attr"].dtype == np.float16) | TypeError
        Require(graph["atom_z"].dtype == np.int16) | TypeError

    # Pre-memo graph payloads are compact. This is the first PyG/model boundary,
    # so each field widens exactly once to the dtype required by its consumer.
    return Data(
        # Node and edge features feed `nn.Linear` projections. Keep the module
        # boundary fp32; AMP can still select lower-precision kernels on GPU.
        x=torch.from_numpy(graph["x"]).to(dtype=torch.float32),

        # PyG message-passing kernels treat `edge_index` as tensor indices.
        # PyTorch indexing/scatter convention is int64 (`torch.long`).
        edge_index=torch.from_numpy(graph["edge_index"]).to(dtype=torch.long),

        edge_attr=torch.from_numpy(graph["edge_attr"]).to(dtype=torch.float32),

        # Atom-Z filtering indexes module buffers with `batch.atom_z`; index
        # tensors need to be int64 for PyTorch gather-style operations.
        atom_z=torch.from_numpy(graph["atom_z"]).to(dtype=torch.long),
    )


def pyg_batch_from_preprocessed_mols(mols: list[PreprocessedMol]) -> Batch:
    """Collate cached molecule payloads into the graph view consumed by models."""

    return Batch.from_data_list([pyg_data_from_preprocessed_mol(mol) for mol in mols])
