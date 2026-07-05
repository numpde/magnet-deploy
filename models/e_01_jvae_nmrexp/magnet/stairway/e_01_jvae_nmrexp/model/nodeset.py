"""
Layout-aware node representations for encoder views and node objectives.

`NodeSet` keeps node features together with their row layout. This is the
boundary needed before node transport becomes generic: objectives should ask
for explicit node sets, not infer padding/slack semantics from a loose mask.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import Tensor
from torch_geometric.utils import to_dense_batch

from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ


# =============================================================================
# Small validation helpers
# =============================================================================
# These helpers keep CUDA checks asynchronous. The shapes here sit on hot model
# paths, so debug validation should not introduce host synchronization unless a
# contract fails.

def _require_tensor_condition(condition: Tensor, error: Exception) -> None:
    """Fail on scalar tensor conditions without forcing CUDA synchronization."""

    if condition.is_cuda:
        torch._assert_async(condition)
    else:
        Require(condition) | error


def _packed_counts(sample_id: Tensor, *, batch_size: int) -> Tensor:
    """Return the per-sample row count for packed ragged storage."""

    counts = sample_id.new_zeros(batch_size)

    if sample_id.numel():
        counts.scatter_add_(0, sample_id, torch.ones_like(sample_id))

    return counts


# =============================================================================
# Layout descriptors
# =============================================================================
# The layout object says how to interpret the first dimensions of `NodeSet.h`.
# It carries storage semantics only. Domain labels such as "atom", "slack", or
# "candidate" come from the module path that produced the node set.

@dataclass(frozen=True, slots=True)
class DenseLayout:
    """
    Complete dense layout.

    `h` is `[B, N, D]`, and every row is a real node row for its producer.
    There is no padding or support mask to consult.
    """


@dataclass(frozen=True, slots=True)
class MaskedDenseLayout:
    """
    Rectangular padded layout.

    `h` is `[B, N, D]`, but only rows with `support[b, n] == True` are
    producer-owned node content. Unsupported rows are storage padding until an
    explicit operation, such as slack filling, gives them semantic content.
    """

    support: Tensor


@dataclass(frozen=True, slots=True)
class PackedLayout:
    """
    Packed ragged layout.

    `h` is `[N_total, D]`; `sample_id[i]` says which batch sample owns row
    `h[i]`. Converting this to rectangular storage requires an explicit width.
    """

    sample_id: Tensor
    batch_size: int


NodeLayout = DenseLayout | MaskedDenseLayout | PackedLayout


@dataclass(frozen=True, slots=True)
class NodeSet:
    """
    Node feature table plus its row layout.

    For dense layouts, `h` is row-major `[B, N, D]`. The row axis is the stable
    address used by pooling, node matching, pressure probes, and visualization.
    Layouts describe only storage and support masks; domain meaning belongs in
    the producing module path, not in this base object.
    """

    h: Tensor
    layout: NodeLayout

    def __post_init__(self) -> None:
        if not __debug__:
            return

        Require(self.h.is_floating_point()) | TypeError(f"{self.h.dtype=}")

        match self.layout:
            case DenseLayout():
                # Complete dense storage is already `[batch, row, feature]`.
                self.h << ℝ[:, :, :]

            case MaskedDenseLayout(support=support):
                # The support mask is part of the storage contract, not a
                # separate objective target. Keeping it here prevents
                # "tensor + unrelated mask path" drift.
                self.h << ℝ[:, :, :]
                support << ℝ[self.h.shape[0], self.h.shape[1]]
                Require(support.dtype == torch.bool) | TypeError(f"{support.dtype=}")
                Require(support.device == self.h.device) | ValueError

            case PackedLayout(sample_id=sample_id, batch_size=batch_size):
                # Packed rows have no rectangular row axis yet. They are
                # useful at sparse/graph boundaries, but must be widened
                # explicitly before tensor-only consumers see them.
                self.h << ℝ[:, :]
                sample_id << ℝ[self.h.shape[0]]
                Require(sample_id.dtype == torch.long) | TypeError(f"{sample_id.dtype=}")
                Require(sample_id.device == self.h.device) | ValueError
                Require(is_positive_int(batch_size)) | ValueError(f"{batch_size=}")

                if sample_id.numel():
                    _require_tensor_condition((sample_id >= 0).all(), ValueError("node sample id < 0"))
                    _require_tensor_condition(
                        # Packed row ids index batch samples, so the only
                        # valid ids are `0, ..., batch_size - 1`.
                        (sample_id < batch_size).all(),
                        ValueError("node sample id >= batch_size"),
                    )
            case _:
                raise TypeError(f"{self.layout=}")

    def require_dense(self) -> Tensor:
        """
        Return complete dense node content `[B, N, D]`.

        This is stricter than "rectangular": masked padding rows are not valid
        node content, so masked-dense storage is rejected here.
        """

        match self.layout:
            case DenseLayout():
                return self.h
            case _:
                raise ValueError(f"{self.layout=}")

    def require_rectangular(self) -> Tensor:
        """
        Return rectangular storage `[B, N, D]`, including unsupported rows.

        This is the tensor-only boundary for consumers that require a fixed
        node axis but do not yet consume support masks. The name is
        `rectangular`, not `dense`, because masked-dense storage contains
        unsupported rows.
        """

        match self.layout:
            case DenseLayout() | MaskedDenseLayout():
                return self.h
            case PackedLayout():
                raise ValueError(f"{self.layout=}")

    def to_masked_dense(self, *, max_width: int | None = None) -> tuple[Tensor, Tensor]:
        """
        Return rectangular storage plus support mask.

        Packed node sets require explicit `max_width`: inferring it from
        `batch.max()` is convenient, but it is exactly the kind of hidden
        runtime-dependent shape choice that makes GPU behavior hard to audit.
        """

        match self.layout:
            case DenseLayout():
                # Complete dense storage has implicit full support.
                support = torch.ones(self.h.shape[:2], device=self.h.device, dtype=torch.bool)
                return self.h, support

            case MaskedDenseLayout(support=support):
                return self.h, support

            case PackedLayout(sample_id=sample_id, batch_size=batch_size):
                if max_width is None:
                    raise ValueError("packed NodeSet needs max_width")

                Require(is_positive_int(max_width)) | ValueError(f"{max_width=}")

                # `to_dense_batch` can infer width from data, but that would
                # make tensor shapes depend on the current batch. Keep width an
                # explicit architectural/data-loader contract.
                _require_tensor_condition(
                    (_packed_counts(sample_id, batch_size=batch_size) <= max_width).all(),
                    AssertionError(f"packed NodeSet exceeds {max_width=}"),
                )

                return to_dense_batch(
                    self.h,
                    batch=sample_id,
                    batch_size=batch_size,
                    max_num_nodes=max_width,
                )

    def flatten_supported(self) -> Tensor:
        """
        Return all supported node rows as `[N_present, D]`.

        This is the right view for batch-level regularizers such as SIGReg:
        every returned row is node content, and storage padding is excluded.
        """

        match self.layout:
            case DenseLayout():
                return self.h.reshape(-1, self.h.shape[-1])

            case MaskedDenseLayout(support=support):
                return self.h[support]

            case PackedLayout():
                return self.h

    def fill_unsupported(self, fill: NodeSet) -> NodeSet:
        """
        Complete a dense padded table by replacing unsupported rows.

        This is the explicit operation needed for graph atoms plus slack nodes:
        the graph view owns the support mask, the slack view supplies valid
        replacement rows, and the result is a complete dense `NodeSet`.
        """

        match self.layout:
            case MaskedDenseLayout(support=support):
                h = self.h
            case _:
                raise ValueError(f"{self.layout=}")

        fill_h = fill.require_dense()

        if __debug__:
            Require(fill_h.shape == h.shape) | ValueError(f"{tuple(fill_h.shape)=} ≠ {tuple(h.shape)=}")

        # The graph/target rows win where they exist. The fill set contributes
        # only where this node set explicitly says storage is unsupported.
        return NodeSet(h=torch.where(support.unsqueeze(-1), h, fill_h), layout=DenseLayout())
