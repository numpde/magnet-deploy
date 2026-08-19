"""
Pooling options for dense padded graph-node tables.

Dense layout:

    node_h:    [B, N, D]
    node_mask: [B, N] bool, True for real nodes and False for padding

Every graph must have at least one real node.
"""

from __future__ import annotations

from typing import Literal

import torch
from torch import Tensor, nn

from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32, SwiGLU


DenseReduce = Literal["mean", "sum", "max"]


def _check_dense_nodes(node_h: Tensor, node_mask: Tensor) -> tuple[int, int, int]:
    """Validate dense node metadata and return `(B, N, D)`."""

    if __debug__:
        node_h << ℝ[:, :, :]
        Require(node_h.is_floating_point()) | TypeError(f"{node_h.dtype=}")
    (batch_size, n_nodes, hidden_dim) = node_h.shape

    if __debug__:
        node_mask << ℝ[batch_size, n_nodes]
        Require(node_mask.dtype == torch.bool) | TypeError(f"{node_mask.dtype=}")
        Require(node_mask.device == node_h.device) | ValueError(f"{node_mask.device=} ≠ {node_h.device=}")

    return batch_size, n_nodes, hidden_dim


def _require_tensor_condition(condition: Tensor, error: Exception) -> None:
    """Fail on scalar tensor conditions without synchronizing CUDA tensors."""

    if condition.is_cuda:
        torch._assert_async(condition)
    else:
        Require(condition) | error


def _require_one_node_per_graph(node_mask: Tensor) -> None:
    """Reject graphs whose dense node axis contains only padding."""

    _require_tensor_condition(
        node_mask.any(dim=1).all(),
        AssertionError("node_mask has an empty graph"),
    )


def _masked_sum(node_h: Tensor, node_mask: Tensor) -> Tensor:
    return node_h.masked_fill(~node_mask.unsqueeze(-1), 0.0).sum(dim=1)


def dense_sum_pool(node_h: Tensor, node_mask: Tensor) -> Tensor:
    """Extensive readout: sum real node states per graph."""

    _check_dense_nodes(node_h, node_mask)
    if __debug__:
        _require_one_node_per_graph(node_mask)

    return _masked_sum(node_h, node_mask)


def dense_mean_pool(node_h: Tensor, node_mask: Tensor) -> Tensor:
    """Intensive readout: average real node states per graph."""

    _check_dense_nodes(node_h, node_mask)
    if __debug__:
        _require_one_node_per_graph(node_mask)
    pooled_sum = _masked_sum(node_h, node_mask)
    pooled_den = node_mask.sum(dim=1, keepdim=True).to(dtype=node_h.dtype).clamp_min(1.0)

    return pooled_sum / pooled_den


def dense_max_pool(node_h: Tensor, node_mask: Tensor) -> Tensor:
    """Presence-style readout: keep the strongest real-node activation."""

    _check_dense_nodes(node_h, node_mask)
    if __debug__:
        _require_one_node_per_graph(node_mask)
    masked = node_h.masked_fill(~node_mask.unsqueeze(-1), torch.finfo(node_h.dtype).min)

    return masked.max(dim=1).values


def dense_pool_nodes(node_h: Tensor, node_mask: Tensor, *, reduce: DenseReduce) -> Tensor:
    """Dispatch the standard single-vector reductions by name."""

    match reduce:
        case "mean":
            return dense_mean_pool(node_h, node_mask)
        case "sum":
            return dense_sum_pool(node_h, node_mask)
        case "max":
            return dense_max_pool(node_h, node_mask)
        case _:
            raise ValueError(f"{reduce=}")


def _dense_weights(node_weight: Tensor, *, node_h: Tensor) -> Tensor:
    """Return node weights as `[B, N, 1]` on the node-state dtype/device."""

    if node_weight.ndim == 2:
        node_weight = node_weight.unsqueeze(-1)

    if __debug__:
        node_weight << ℝ[node_h.shape[0], node_h.shape[1], 1]
        Require(node_weight.device == node_h.device) | ValueError(f"{node_weight.device=} ≠ {node_h.device=}")

    return node_weight.to(dtype=node_h.dtype)


def dense_weighted_sum_pool(node_h: Tensor, node_mask: Tensor, node_weight: Tensor) -> Tensor:
    """Weighted extensive readout; zero-weight real nodes contribute nothing."""

    _check_dense_nodes(node_h, node_mask)
    if __debug__:
        _require_one_node_per_graph(node_mask)
    weights = _dense_weights(node_weight, node_h=node_h)

    return _masked_sum(node_h * weights, node_mask)


def dense_weighted_mean_pool(node_h: Tensor, node_mask: Tensor, node_weight: Tensor) -> Tensor:
    """Weighted intensive readout normalized by the real-node weight mass."""

    _check_dense_nodes(node_h, node_mask)
    if __debug__:
        _require_one_node_per_graph(node_mask)
    weights = _dense_weights(node_weight, node_h=node_h)
    masked_weights = weights.masked_fill(~node_mask.unsqueeze(-1), 0.0)
    pooled_sum = _masked_sum(node_h * weights, node_mask)
    pooled_den = masked_weights.sum(dim=1).clamp_min(1.0)

    return pooled_sum / pooled_den


def dense_mean_sum_count_pool(node_h: Tensor, node_mask: Tensor) -> Tensor:
    """Concatenate mean, sum, and `log1p(node_count)` per graph."""

    _check_dense_nodes(node_h, node_mask)
    if __debug__:
        _require_one_node_per_graph(node_mask)
    sum_h = _masked_sum(node_h, node_mask)
    count = node_mask.sum(dim=1, keepdim=True).to(dtype=node_h.dtype)
    mean_h = sum_h / count.clamp_min(1.0)

    return torch.cat([mean_h, sum_h, torch.log1p(count)], dim=-1)


class DenseAttentionPool(nn.Module):
    """
    Learned-query attention pooling over dense nodes.

    Learned slots query the node set and return `[B, slot_count, hidden_dim]`.
    """

    def __init__(
            self,
            *,
            hidden_dim: int,
            slot_count: int,
            num_heads: int,
            dropout: float,
    ) -> None:
        super().__init__()

        Require(is_positive_int(hidden_dim)) | ValueError(f"{hidden_dim=}")
        Require(is_positive_int(slot_count)) | ValueError(f"{slot_count=}")
        Require(is_positive_int(num_heads)) | ValueError(f"{num_heads=}")
        Require(hidden_dim % num_heads == 0) | ValueError(f"{hidden_dim=} {num_heads=}")
        Require(type(dropout) in (int, float) and 0.0 <= dropout < 1.0) | ValueError(f"{dropout=}")

        self.hidden_dim = hidden_dim
        self.slot_count = slot_count
        self.num_heads = num_heads
        self.dropout = float(dropout)

        self.slot_seeds = nn.Parameter(torch.empty(self.slot_count, self.hidden_dim))
        self.query_norm = RMSNormFp32(self.hidden_dim, eps=1e-6)
        self.node_norm = RMSNormFp32(self.hidden_dim, eps=1e-6)
        # Keep `MultiheadAttention` here: PyTorch routes it through optimized
        # SDPA when possible while preserving the padding-mask API we need.
        self.attn = nn.MultiheadAttention(
            embed_dim=self.hidden_dim,
            num_heads=self.num_heads,
            dropout=self.dropout,
            batch_first=True,
        )
        self.ffn_norm = RMSNormFp32(self.hidden_dim, eps=1e-6)
        self.ffn = SwiGLU(self.hidden_dim, dropout=self.dropout)

        nn.init.orthogonal_(self.slot_seeds)

    def forward(self, node_h: Tensor, node_mask: Tensor) -> Tensor:
        batch_size, _, hidden_dim = _check_dense_nodes(node_h, node_mask)
        if __debug__:
            Require(hidden_dim == self.hidden_dim) | ValueError(f"{hidden_dim=} {self.hidden_dim=}")
            _require_one_node_per_graph(node_mask)

        slot_queries = self.slot_seeds.unsqueeze(0).expand(batch_size, -1, -1)
        node_h = self.node_norm(node_h)
        pooled_slots, _ = self.attn(
            query=self.query_norm(slot_queries),
            key=node_h,
            value=node_h,
            key_padding_mask=~node_mask,
            need_weights=False,
        )

        slots = slot_queries + pooled_slots

        return slots + self.ffn(self.ffn_norm(slots))


class DenseReadoutTokenPool(nn.Module):
    """
    Append learned readout tokens and self-attend over nodes plus tokens.

    Returns only the updated readout-token block `[B, token_count, hidden_dim]`.
    """

    def __init__(
            self,
            *,
            hidden_dim: int,
            token_count: int,
            num_heads: int,
            dropout: float,
    ) -> None:
        super().__init__()

        Require(is_positive_int(hidden_dim)) | ValueError(f"{hidden_dim=}")
        Require(is_positive_int(token_count)) | ValueError(f"{token_count=}")
        Require(is_positive_int(num_heads)) | ValueError(f"{num_heads=}")
        Require(hidden_dim % num_heads == 0) | ValueError(f"{hidden_dim=} {num_heads=}")
        Require(type(dropout) in (int, float) and 0.0 <= dropout < 1.0) | ValueError(f"{dropout=}")

        self.hidden_dim = hidden_dim
        self.token_count = token_count
        self.num_heads = num_heads
        self.dropout = float(dropout)

        self.readout_tokens = nn.Parameter(torch.empty(self.token_count, self.hidden_dim))
        self.attn_norm = RMSNormFp32(self.hidden_dim, eps=1e-6)
        self.attn = nn.MultiheadAttention(
            embed_dim=self.hidden_dim,
            num_heads=self.num_heads,
            dropout=self.dropout,
            batch_first=True,
        )

        nn.init.orthogonal_(self.readout_tokens)

    def forward(self, node_h: Tensor, node_mask: Tensor) -> Tensor:
        batch_size, _, hidden_dim = _check_dense_nodes(node_h, node_mask)
        if __debug__:
            Require(hidden_dim == self.hidden_dim) | ValueError(f"{hidden_dim=} {self.hidden_dim=}")
            _require_one_node_per_graph(node_mask)

        readout_tokens = self.readout_tokens.unsqueeze(0).expand(batch_size, -1, -1)
        x = torch.cat([node_h, readout_tokens], dim=1)
        token_mask = torch.ones((batch_size, self.token_count), device=node_mask.device, dtype=torch.bool)
        mask = torch.cat([node_mask, token_mask], dim=1)
        x_norm = self.attn_norm(x)

        y, _ = self.attn(
            query=x_norm,
            key=x_norm,
            value=x_norm,
            key_padding_mask=~mask,
            need_weights=False,
        )

        y = x + y

        return y[:, -self.token_count:, :]
