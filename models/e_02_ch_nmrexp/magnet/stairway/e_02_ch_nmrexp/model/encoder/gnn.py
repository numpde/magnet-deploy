"""
Sparse molecular graph encoder for atom-node signatures.

The encoder consumes the PyG graph batch produced by the molecule pipeline:
`batch.x` is `[N_total, E02_ATOM_FEATURE_DIM]`, `batch.edge_index` is `[2, E]`, and
`batch.edge_attr` is `[E, edge_in_dim]`. Every projected graph node continues to
the shared dense-node path after message passing.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor
from torch_geometric.nn import BatchNorm
from torch_geometric.nn import GINEConv

from magnet.stairway.e_02_ch_nmrexp.data.molecule_graph import E02_ATOM_FEATURE_DIM
from magnet.utils.misc import Require, is_positive_int


def rmsnorm_no_weight(x: Tensor, eps: float = 1e-6) -> Tensor:
    """Parameter-free RMS normalization; compute RMS stats in fp32."""

    x_fp32 = x.float()
    rms = x_fp32.square().mean(dim=-1, keepdim=True).add(eps).rsqrt()
    return (x_fp32 * rms).to(dtype=x.dtype)


@dataclass(frozen=True, slots=True)
class MolecularGNNOutput:
    """
    Sparse atom-node table after GNN encoding.

    `node_h` is `[N_atoms, hidden_dim]`; `node_batch` is `[N_atoms]`
    and maps each sparse row back to its graph in the PyG batch. The total
    graph count belongs to the densification caller.
    """

    node_h: Tensor
    node_batch: Tensor

    def __post_init__(self) -> None:
        if not __debug__:
            return

        # Keep this boundary check metadata-only: this output is produced every
        # forward pass, so no value reductions or CUDA synchronizations belong here.
        Require(self.node_h.ndim == 2) | ValueError
        Require(self.node_batch.ndim == 1) | ValueError
        Require(self.node_batch.shape[0] == self.node_h.shape[0]) | ValueError
        Require(self.node_h.is_floating_point()) | TypeError
        Require(self.node_batch.dtype == torch.long) | TypeError
        Require(self.node_batch.device == self.node_h.device) | ValueError


class _MolecularGNNBlock(nn.Module):
    """One residual edge-aware message-passing block over atom rows."""

    def __init__(self, *, hidden_dim: int, dropout: float) -> None:
        super().__init__()

        self.conv = GINEConv(
            nn=nn.Sequential(
                nn.Linear(hidden_dim, hidden_dim),
                nn.SiLU(),
                nn.Linear(hidden_dim, hidden_dim),
            ),
            edge_dim=hidden_dim,
            train_eps=True,
        )
        self.norm = BatchNorm(hidden_dim)
        self.dropout = nn.Dropout(float(dropout))

    def forward(self, node_h: Tensor, edge_index: Tensor, edge_h: Tensor) -> Tensor:
        update = self.conv(node_h, edge_index, edge_attr=edge_h)
        update = self.dropout(F.silu(self.norm(update)))

        return node_h + update


class MolecularGNN(nn.Module):
    """
    Edge-aware residual molecular GNN.

    Atom and bond feature rows are projected once into `hidden_dim`. Each block
    uses `GINEConv`, so bond features participate in message passing rather
    than being ignored after graph construction. Residual updates preserve node
    identity across layers, which is the local antidote to the oversmoothing
    observed when deep message passing has no direct identity path.
    """

    def __init__(
            self,
            edge_in_dim: int,
            hidden_dim: int,
            num_layers: int,
            dropout: float,
            do_rmsnorm_per_node: bool,
            layer_readout: str,
    ) -> None:
        super().__init__()

        # Model geometry comes from config, not free-form user input. Reject
        # coercible strings/bools here instead of silently normalizing them into
        # real layer sizes.
        Require(is_positive_int(edge_in_dim)) | ValueError(f"{edge_in_dim=}")
        Require(is_positive_int(hidden_dim)) | ValueError(f"{hidden_dim=}")
        Require(is_positive_int(num_layers)) | ValueError(f"{num_layers=}")
        Require(type(dropout) in (int, float)) | TypeError(f"{dropout=}")
        Require(0.0 <= dropout < 1.0) | ValueError(f"{dropout=}")
        Require(type(do_rmsnorm_per_node) is bool) | TypeError(f"{do_rmsnorm_per_node=}")
        Require(layer_readout == "learned_softmax") | ValueError(f"{layer_readout=}")

        self.node_in_dim = E02_ATOM_FEATURE_DIM
        self.edge_in_dim = edge_in_dim
        self.hidden_dim = hidden_dim

        self.node_projection = nn.Linear(self.node_in_dim, hidden_dim)
        self.edge_projection = nn.Linear(edge_in_dim, hidden_dim)
        self.layers = nn.ModuleList(
            [
                _MolecularGNNBlock(hidden_dim=hidden_dim, dropout=dropout)
                for _ in range(num_layers)
            ],
        )
        self.layer_weights = nn.Parameter(torch.zeros(num_layers))
        self.layer_readout = layer_readout
        self.do_rmsnorm_per_node = do_rmsnorm_per_node

    def forward(self, batch) -> MolecularGNNOutput:
        """Return every projected atom row after full-graph message passing."""

        if __debug__:
            Require(batch.x.shape[-1] == self.node_in_dim) | ValueError(f"{batch.x.shape=}")
            Require(batch.edge_attr.shape[-1] == self.edge_in_dim) | ValueError(f"{batch.edge_attr.shape=}")
            Require(batch.edge_index.dtype == torch.long) | TypeError(f"{batch.edge_index.dtype=}")

        node_h = self.node_projection(batch.x)
        edge_h = self.edge_projection(batch.edge_attr)

        states = []

        for layer in self.layers:
            node_h = layer(node_h, batch.edge_index, edge_h)
            states.append(node_h)

        weights = torch.softmax(self.layer_weights, dim=0).to(dtype=node_h.dtype)
        node_h = torch.einsum("l,lnd->nd", weights, torch.stack(states))

        if self.do_rmsnorm_per_node:
            node_h = rmsnorm_no_weight(node_h)

        return MolecularGNNOutput(node_h=node_h, node_batch=batch.batch)
