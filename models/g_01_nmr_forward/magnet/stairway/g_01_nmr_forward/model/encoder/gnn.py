"""
Sparse molecular graph encoder for atom-node signatures.

Provenance: copied from E02's model/encoder/gnn.py.
Adaptation: uses the shared graph feature width rather than E02's alias.
A C-only implicit-H batch with one atom row uses BatchNorm's running
statistics in training; one row has no batch variance to estimate.
The internal output carrier has one producer: encoder operations produce node
rows and the PyG batch supplies graph indices. Feature/config contracts are
checked at their input boundaries.

The encoder consumes the PyG graph batch produced by the molecule pipeline:
`batch.x` is `[N_total, ATOM_VOCAB_SIZES_TOTAL]`, `batch.edge_index` is `[2, E]`,
and `batch.edge_attr` is `[E, edge_in_dim]`. It returns one row per graph atom.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F
from torch import Tensor
from torch_geometric.nn import BatchNorm
from torch_geometric.nn import GINEConv

from magnet.mol.pyg_tools import ATOM_VOCAB_SIZES_TOTAL
from magnet.utils.misc import Require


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
        self.norm = BatchNorm(hidden_dim, allow_single_element=True)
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
        for name, value in (("edge_in_dim", edge_in_dim), ("hidden_dim", hidden_dim), ("num_layers", num_layers)):
            Require(type(value) is int) | TypeError(
                f"MolecularGNN: cannot construct encoder; {name} must be a plain integer to define model geometry.",
            )
            Require(value >= 1) | ValueError(
                f"MolecularGNN: cannot construct encoder; {name} must be at least 1 for a nonempty dimension or layer stack.",
            )
        Require(type(dropout) in (int, float)) | TypeError(
            "MolecularGNN: cannot construct encoder; dropout must be a plain int or float probability.",
        )
        Require(0.0 <= dropout < 1.0) | ValueError(
            "MolecularGNN: cannot construct encoder; dropout must be finite and in [0, 1) so message-passing updates can be retained.",
        )
        Require(type(do_rmsnorm_per_node) is bool) | TypeError(
            "MolecularGNN: cannot construct encoder; do_rmsnorm_per_node must be a bool to select per-node normalization.",
        )
        Require(type(layer_readout) is str) | TypeError(
            "MolecularGNN: cannot construct encoder; layer_readout must be a string naming the layer-combination method.",
        )
        Require(layer_readout == "learned_softmax") | ValueError(
            "MolecularGNN: cannot construct encoder; layer_readout supports only 'learned_softmax' to combine encoder layers.",
        )

        self.node_in_dim = ATOM_VOCAB_SIZES_TOTAL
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
        self.do_rmsnorm_per_node = do_rmsnorm_per_node

    def forward(self, batch) -> MolecularGNNOutput:
        """Return every projected atom row after full-graph message passing."""

        if __debug__:
            Require(batch.x.shape[-1] == self.node_in_dim) | ValueError(
                f"MolecularGNN: cannot encode molecular graph; batch.x has feature width {batch.x.shape[-1]}; node projection requires width {self.node_in_dim}.",
            )
            Require(batch.edge_attr.shape[-1] == self.edge_in_dim) | ValueError(
                f"MolecularGNN: cannot encode molecular graph; batch.edge_attr has feature width {batch.edge_attr.shape[-1]}; edge projection requires width {self.edge_in_dim}.",
            )
            Require(batch.edge_index.dtype == torch.long) | TypeError(
                f"MolecularGNN: cannot encode molecular graph; batch.edge_index has dtype {batch.edge_index.dtype}; message passing requires torch.long indices.",
            )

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
