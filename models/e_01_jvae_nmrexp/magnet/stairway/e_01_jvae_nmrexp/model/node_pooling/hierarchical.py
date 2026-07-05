"""
Hierarchical transformer pooling for dense node tables.

This module owns the reusable dense-token reduction:

    token_h:    [B, N, D]
    token_mask: [B, N] bool, True for rows visible to the first attention level

`N` is the producer's node/candidate row axis. The pooler keeps that row-major
contract at its boundary so the same module can consume padded GNN nodes or
dense NMR candidate slots. Inside each reduction level, SDPA helpers handle the
temporary head-major attention layout.

The output is a smaller dense table `[B, K, D]`. It is still a token table, not
yet a graph-level Gaussian or classifier head.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch
from torch import Tensor, nn

from magnet.stairway.e_01_jvae_nmrexp.model.transformer import ProjectedSDPA
from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32, SwiGLU


def _require_tensor_condition(condition: Tensor, error: Exception) -> None:
    """Fail on scalar tensor conditions without synchronizing CUDA tensors."""

    if condition.is_cuda:
        torch._assert_async(condition)
    else:
        Require(condition) | error


def _require_nonempty_samples(token_mask: Tensor) -> None:
    """Reject samples whose first-level attention would see only padding."""

    _require_tensor_condition(
        token_mask.any(dim=1).all(),
        AssertionError("token_mask has an empty sample"),
    )


def _level_slot_counts(*, input_slots: int, reduction_factor: int, output_slots: int) -> tuple[int, ...]:
    """Return the token-table width after each reduction level."""

    counts = []
    slots = input_slots

    while slots > output_slots:
        slots = max(output_slots, math.ceil(slots / reduction_factor))
        counts.append(slots)

    return tuple(counts)


def _masked_mean(tokens: Tensor, token_mask: Tensor | None) -> Tensor:
    """Return one input-derived anchor vector per sample."""

    if token_mask is None:
        return tokens.mean(dim=1)

    weights = token_mask.unsqueeze(-1).to(dtype=tokens.dtype)

    return (tokens * weights).sum(dim=1) / weights.sum(dim=1).clamp_min(1.0)


@dataclass(frozen=True)
class DenseHierarchicalTransformerPoolConfig:
    """
    Shape and capacity contract for hierarchical dense-token pooling.

    The pooler consumes exactly `input_slots` rows of width `token_dim` and
    returns exactly `output_slots` learned summary rows of the same width.
    """

    use_node_mask: bool
    query_anchor: str
    token_dim: int
    input_slots: int
    output_slots: int
    reduction_factor: int
    num_heads: int
    dropout: float
    query_init_std: float
    do_output_rmsnorm: bool

    def __post_init__(self) -> None:
        """Validate the closed pooling config contract before modules are built."""

        for value in (self.token_dim, self.input_slots, self.output_slots, self.reduction_factor, self.num_heads):
            Require(is_positive_int(value)) | ValueError

        Require(self.token_dim % self.num_heads == 0) | ValueError
        Require(self.reduction_factor >= 2) | ValueError
        Require(self.output_slots < self.input_slots) | ValueError
        Require(type(self.dropout) in (int, float)) | TypeError(f"{self.dropout=}")
        Require(0.0 <= self.dropout < 1.0) | ValueError(f"{self.dropout=}")
        Require(type(self.query_init_std) in (int, float)) | TypeError(f"{self.query_init_std=}")
        Require(self.query_init_std >= 0.0) | ValueError(f"{self.query_init_std=}")
        Require(type(self.do_output_rmsnorm) is bool) | TypeError
        Require(type(self.use_node_mask) is bool) | TypeError
        Require(self.query_anchor == "masked_mean") | ValueError(f"{self.query_anchor=}")


class _HierarchicalPoolLevel(nn.Module):
    """
    Reduce an unordered token table to a smaller input-anchored table.

    Each query is the visible-token mean plus a learned offset. The offset lets
    summaries specialize, but it is not added back as residual content; the
    output stays anchored in the input value stream.
    """

    def __init__(
            self,
            *,
            token_dim: int,
            output_slots: int,
            num_heads: int,
            dropout: float,
            query_anchor: str,
            query_init_std: float,
    ) -> None:
        super().__init__()

        self.query_offsets = nn.Parameter(torch.empty(output_slots, token_dim))
        self.query_anchor = query_anchor
        self.query_norm = RMSNormFp32(token_dim, eps=1e-6)
        self.token_norm = RMSNormFp32(token_dim, eps=1e-6)

        self.attn = ProjectedSDPA(
            hidden_dim=token_dim,
            num_query_heads=num_heads,
            num_kv_heads=num_heads,
            dropout=dropout,
            with_bias=False,
        )
        self.attn_dropout = nn.Dropout(dropout)
        self.ffn_norm = RMSNormFp32(token_dim, eps=1e-6)
        self.ffn = SwiGLU(token_dim, out_dim=token_dim, dropout=dropout, bias=False)

        nn.init.normal_(self.query_offsets, mean=0.0, std=query_init_std)

    def forward(self, tokens: Tensor, token_mask: Tensor | None) -> Tensor:
        """Return this level's learned summary table."""

        match self.query_anchor:
            case "masked_mean":
                anchor = _masked_mean(tokens, token_mask).unsqueeze(1)
            case _:
                raise ValueError(f"{self.query_anchor=}")

        queries = anchor + self.query_offsets.unsqueeze(0)
        memory = self.token_norm(tokens)
        query = self.query_norm(queries)

        # Learned summary queries read the padded source-token table. The mask
        # applies only to the source K/V rows; summary query rows are dense.
        update = self.attn(
            query=query,
            key=memory,
            value=memory,
            key_mask=token_mask,
        )

        summaries = self.attn_dropout(update)

        return summaries + self.ffn(self.ffn_norm(summaries))


class DenseHierarchicalTransformerPool(nn.Module):
    """
    Pool a dense token table by repeated learned-query reductions.

    `input_slots`, `reduction_factor`, and `output_slots` define the reduction
    schedule, for example `64 -> 32 -> 16 -> 8 -> 4 -> 2 -> 1`. The first level
    can respect padding via `token_mask`; later levels are dense because the
    learned summary rows are always present. The module returns summary tokens;
    task-specific heads decide what those summaries mean.
    """

    def __init__(self, config: DenseHierarchicalTransformerPoolConfig) -> None:
        super().__init__()

        self.config = config

        self.input_norm = RMSNormFp32(config.token_dim, eps=1e-6)

        self.level_slot_counts = _level_slot_counts(
            input_slots=config.input_slots,
            reduction_factor=config.reduction_factor,
            output_slots=config.output_slots,
        )

        self.levels = nn.ModuleList(
            [
                _HierarchicalPoolLevel(
                    token_dim=config.token_dim,
                    output_slots=output_slots,
                    num_heads=config.num_heads,
                    dropout=config.dropout,
                    query_anchor=config.query_anchor,
                    query_init_std=config.query_init_std,
                )
                for output_slots in self.level_slot_counts
            ],
        )

        self.output_norm = RMSNormFp32(config.token_dim, eps=1e-6) if config.do_output_rmsnorm else nn.Identity()

    def forward(self, token_h: Tensor, token_mask: Tensor | None = None) -> Tensor:
        """
        Return the reduced dense token table.

        Pass `token_mask=None` for fixed-width all-present tables; that keeps the
        first attention level on its unmasked fast path. When provided, the mask
        only hides padding rows from the first reduction level.
        The returned table stays `[B, K, D]` so downstream posterior heads can
        decide whether to flatten, pool again, or expose the summary rows.
        """

        if __debug__:
            Require(token_h.is_floating_point()) | TypeError
            Require(token_h.device == self.input_norm.weight.device) | ValueError
            token_h << ℝ[:, self.config.input_slots, self.config.token_dim]

        batch_size = token_h.shape[0]

        if __debug__ and (token_mask is not None):
            Require(token_mask.device == token_h.device) | ValueError
            Require(token_mask.dtype == torch.bool) | TypeError
            token_mask << ℝ[batch_size, self.config.input_slots,]

            _require_nonempty_samples(token_mask)

        tokens = self.input_norm(token_h)
        mask = token_mask

        for level in self.levels:
            tokens = level(tokens, mask)
            # Learned-query summaries are dense by construction; avoid passing
            # an all-false padding mask to later attention kernels.
            mask = None

        return self.output_norm(tokens)
