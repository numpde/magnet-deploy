"""
Pooling options for sparse PyG graph-node tables.

Sparse layout:

    node_h:     [total_nodes, D]
    node_batch: [total_nodes] long graph ids

Every graph id in `[0, num_graphs)` must have at least one node.
"""

from __future__ import annotations

from typing import Literal

import torch
from torch import Tensor, nn
from torch_geometric.utils import scatter, to_dense_batch

from magnet.stairway.e_01_jvae_nmrexp.model.node_pooling.nodes_dense import (
    DenseAttentionPool,
    DenseReadoutTokenPool,
)
from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ


SparseReduce = Literal["mean", "sum", "max"]


def _check_sparse_nodes(node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> tuple[int, int]:
    """
    Validate the sparse node table shape contract and return `(Ntotal, D)`.

    `node_h[i]` is one node state; `node_batch[i]` is the graph row that owns
    it. This helper checks shape, dtype, device, and `num_graphs`. Graph-id
    range, ordering, and non-empty graph rows are enforced at the pooling or
    dense-conversion boundary where they matter.
    """

    if __debug__:
        node_h << ℝ[:, :]
        Require(node_h.is_floating_point()) | TypeError(f"{node_h.dtype=}")
    (n_nodes, hidden_dim) = node_h.shape

    if __debug__:
        node_batch << ℝ[n_nodes]
        Require(node_batch.dtype == torch.long) | TypeError(f"{node_batch.dtype=}")
        Require(node_batch.device == node_h.device) | ValueError(f"{node_batch.device=} ≠ {node_h.device=}")
        Require(is_positive_int(num_graphs)) | ValueError(f"{num_graphs=}")

    return n_nodes, hidden_dim


def _check_max_num_nodes(max_num_nodes: int) -> None:
    """Validate the requested padded node-axis width."""
    Require(is_positive_int(max_num_nodes)) | ValueError(f"{max_num_nodes=}")


def _require_tensor_condition(condition: Tensor, error: Exception) -> None:
    """Fail on scalar tensor conditions without synchronizing CUDA tensors."""

    if condition.is_cuda:
        torch._assert_async(condition)
    else:
        Require(condition) | error


def _scatter_nodes(node_h: Tensor, node_batch: Tensor, *, num_graphs: int, reduce: SparseReduce) -> Tensor:
    """Scatter node rows to graph rows with PyG's reduction primitive."""
    return scatter(node_h, node_batch, dim=0, dim_size=num_graphs, reduce=reduce)


def _graph_node_counts(node_batch: Tensor, *, num_graphs: int) -> Tensor:
    return scatter(node_batch.new_ones(node_batch.shape[0]), node_batch, dim=0, dim_size=num_graphs, reduce="sum")


def _require_one_node_per_graph(node_batch: Tensor, *, num_graphs: int) -> Tensor:
    """Return per-graph node counts after rejecting empty graph ids."""

    if node_batch.numel():
        _require_tensor_condition((node_batch >= 0).all(), ValueError("node_batch < 0"))
        _require_tensor_condition((node_batch < num_graphs).all(), ValueError("node_batch ≥ num_graphs"))

    counts = _graph_node_counts(node_batch, num_graphs=num_graphs)

    _require_tensor_condition((counts >= 1).all(), AssertionError("node_batch has an empty graph"))

    return counts


def _require_dense_batch_contract(node_batch: Tensor, *, num_graphs: int, max_num_nodes: int) -> None:
    """
    Enforce the extra contract needed before `to_dense_batch`.

    `max_num_nodes` is the requested dense width. It must be at least the
    largest per-graph node count in this batch; otherwise the dense table
    cannot represent all sparse node rows.
    """

    if node_batch.numel() >= 2:
        _require_tensor_condition(
            (node_batch[1:] >= node_batch[:-1]).all(),
            AssertionError("node_batch must be ordered"),
        )

    counts = _require_one_node_per_graph(node_batch, num_graphs=num_graphs)

    _require_tensor_condition((counts <= max_num_nodes).all(), AssertionError(f"graph exceeds {max_num_nodes=}"))


def sparse_pool_nodes(
        node_h: Tensor,
        node_batch: Tensor,
        *,
        num_graphs: int,
        reduce: SparseReduce,
) -> Tensor:
    """Pool flat sparse node states to one vector per graph by scatter."""

    _check_sparse_nodes(node_h, node_batch, num_graphs=num_graphs)
    if __debug__:
        _require_one_node_per_graph(node_batch, num_graphs=num_graphs)

    return _scatter_nodes(node_h, node_batch, num_graphs=num_graphs, reduce=reduce)


def sparse_mean_pool(node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> Tensor:
    """Intensive graph readout: average node states per graph."""
    return sparse_pool_nodes(node_h, node_batch, num_graphs=num_graphs, reduce="mean")


def sparse_sum_pool(node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> Tensor:
    """Extensive graph readout: sum node states per graph."""
    return sparse_pool_nodes(node_h, node_batch, num_graphs=num_graphs, reduce="sum")


def sparse_max_pool(node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> Tensor:
    """Presence-style readout: keep the strongest node activation."""
    return sparse_pool_nodes(node_h, node_batch, num_graphs=num_graphs, reduce="max")


def _column_weights(node_weight: Tensor, *, n_nodes: int, like: Tensor) -> Tensor:
    """Return node weights as `[Ntotal, 1]` on the node-state dtype/device."""

    if node_weight.ndim == 1:
        node_weight = node_weight.unsqueeze(-1)

    if __debug__:
        node_weight << ℝ[n_nodes, 1]
        Require(node_weight.device == like.device) | ValueError(f"{node_weight.device=} ≠ {like.device=}")

    return node_weight.to(dtype=like.dtype)


def sparse_weighted_sum_pool(
        node_h: Tensor,
        node_batch: Tensor,
        node_weight: Tensor,
        *,
        num_graphs: int,
) -> Tensor:
    """Weighted extensive readout; zero-weight nodes contribute nothing."""

    n_nodes, _ = _check_sparse_nodes(node_h, node_batch, num_graphs=num_graphs)
    if __debug__:
        _require_one_node_per_graph(node_batch, num_graphs=num_graphs)
    weights = _column_weights(node_weight, n_nodes=n_nodes, like=node_h)

    return _scatter_nodes(node_h * weights, node_batch, num_graphs=num_graphs, reduce="sum")


def sparse_weighted_mean_pool(
        node_h: Tensor,
        node_batch: Tensor,
        node_weight: Tensor,
        *,
        num_graphs: int,
) -> Tensor:
    """Weighted intensive readout normalized by per-graph weight mass."""

    n_nodes, _ = _check_sparse_nodes(node_h, node_batch, num_graphs=num_graphs)
    if __debug__:
        _require_one_node_per_graph(node_batch, num_graphs=num_graphs)
    weights = _column_weights(node_weight, n_nodes=n_nodes, like=node_h)

    pooled_sum = _scatter_nodes(node_h * weights, node_batch, num_graphs=num_graphs, reduce="sum")
    pooled_den = _scatter_nodes(weights, node_batch, num_graphs=num_graphs, reduce="sum")

    return pooled_sum / pooled_den.clamp_min(1.0)


def sparse_mean_sum_count_pool(node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> Tensor:
    """Concatenate mean, sum, and `log1p(node_count)` per graph."""

    _check_sparse_nodes(node_h, node_batch, num_graphs=num_graphs)
    if __debug__:
        count = _require_one_node_per_graph(node_batch, num_graphs=num_graphs).unsqueeze(-1)
    else:
        count = _graph_node_counts(node_batch, num_graphs=num_graphs).unsqueeze(-1)
    sum_h = _scatter_nodes(node_h, node_batch, num_graphs=num_graphs, reduce="sum")
    count = count.to(dtype=node_h.dtype)
    mean_h = sum_h / count

    return torch.cat([mean_h, sum_h, torch.log1p(count)], dim=-1)


def sparse_to_dense_nodes(
        node_h: Tensor,
        node_batch: Tensor,
        *,
        num_graphs: int,
        max_num_nodes: int,
) -> tuple[Tensor, Tensor]:
    """
    Pad sparse graph nodes to `[B, Nmax, D]` plus mask `[B, Nmax]`.

    This is the sparse-graph to row-table boundary. PyG message passing uses
    packed rows `[N_total, D]` plus `node_batch`; the shared pooler, node
    objectives, and decoder latent side consume rectangular node rows
    `[B, Nmax, D]` with a matching row mask.

    `max_num_nodes` is the requested padded node-axis width. It must be at
    least the largest per-graph node count in this sparse batch; otherwise
    dense conversion cannot represent all nodes. This wrapper checks overflow
    before calling `to_dense_batch`.

    Passing both `num_graphs` and `max_num_nodes` avoids PyG's inferred-shape
    path. Without them, PyG converts tensor maxima to Python ints to allocate
    the dense shape; on CUDA that host scalar conversion synchronizes.
    """

    if __debug__:
        _check_sparse_nodes(node_h, node_batch, num_graphs=num_graphs)
        _check_max_num_nodes(max_num_nodes)
        _require_dense_batch_contract(node_batch, num_graphs=num_graphs, max_num_nodes=max_num_nodes)

    dense, mask = to_dense_batch(
        node_h,
        node_batch,
        batch_size=num_graphs,
        max_num_nodes=max_num_nodes,
    )

    return dense, mask


class SparseAttentionPool(nn.Module):
    """
    Sparse adapter for learned-query dense pooling.

    The attention implementation belongs to `DenseAttentionPool`; this class
    only converts PyG's flat node layout to the padded layout it consumes.
    """

    def __init__(
            self,
            *,
            hidden_dim: int,
            slot_count: int,
            num_heads: int,
            dropout: float,
            max_num_nodes: int,
    ) -> None:
        super().__init__()

        _check_max_num_nodes(max_num_nodes)
        self.max_num_nodes = max_num_nodes
        self.dense_pool = DenseAttentionPool(
            hidden_dim=hidden_dim,
            slot_count=slot_count,
            num_heads=num_heads,
            dropout=dropout,
        )

    def forward(self, node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> Tensor:
        dense, mask = sparse_to_dense_nodes(
            node_h,
            node_batch,
            num_graphs=num_graphs,
            max_num_nodes=self.max_num_nodes,
        )

        return self.dense_pool(dense, mask)


class SparseReadoutTokenPool(nn.Module):
    """
    Sparse adapter for learned readout-token dense pooling.

    The graph-token implementation belongs to `DenseReadoutTokenPool`; this
    class only converts PyG's flat node layout to dense node tables.
    """

    def __init__(
            self,
            *,
            hidden_dim: int,
            token_count: int,
            num_heads: int,
            dropout: float,
            max_num_nodes: int,
    ) -> None:
        super().__init__()

        _check_max_num_nodes(max_num_nodes)
        self.max_num_nodes = max_num_nodes
        self.dense_pool = DenseReadoutTokenPool(
            hidden_dim=hidden_dim,
            token_count=token_count,
            num_heads=num_heads,
            dropout=dropout,
        )

    def forward(self, node_h: Tensor, node_batch: Tensor, *, num_graphs: int) -> Tensor:
        dense, mask = sparse_to_dense_nodes(
            node_h,
            node_batch,
            num_graphs=num_graphs,
            max_num_nodes=self.max_num_nodes,
        )

        return self.dense_pool(dense, mask)
