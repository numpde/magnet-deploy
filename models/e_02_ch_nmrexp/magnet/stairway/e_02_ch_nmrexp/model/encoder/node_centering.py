"""Node-table centering for removing per-sample common mode."""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import Tensor, nn

from magnet import log
from magnet.utils.misc import Require, once


def _require_real_rows(node_mask: Tensor) -> None:
    """Fail if any sample has no `True` real/semantic node rows."""

    has_node = node_mask.any(dim=1).all()

    if node_mask.is_cuda:
        torch._assert_async(has_node)
    else:
        Require(has_node) | AssertionError


@dataclass(frozen=True)
class NodeMeanCenteringConfig:
    """Fraction of the per-sample node mean to subtract from `[B, M, D]`."""

    mean_frac: float

    def __post_init__(self) -> None:
        Require(type(self.mean_frac) in (int, float)) | TypeError
        Require(0.0 <= self.mean_frac) | ValueError

        if self.mean_frac > 1:
            # Over-centering is an explicit experiment knob: values just above
            # one subtract a little more than the sample mean. Warn once so
            # accidental overshoot is visible, but do not reject the run.
            once(log.warning)(f"{self.mean_frac=} > 1")


class NodeMeanCentering(nn.Module):
    """
    Remove the per-sample node common mode without changing `[B, M, D]`.

    With `node_mask`, `True` rows are real/semantic nodes: they define the
    mean and receive centering. `False` rows are padding and are returned
    unchanged.
    """

    def __init__(self, config: NodeMeanCenteringConfig) -> None:
        super().__init__()

        self.mean_frac = float(config.mean_frac)

    def forward(self, node_h: Tensor, node_mask: Tensor | None = None) -> Tensor:
        if self.mean_frac == 0.0:
            return node_h

        node_h_fp32 = node_h.float()

        if node_mask is None:
            mean = node_h_fp32.mean(dim=1, keepdim=True)
            return node_h - (self.mean_frac * mean).to(dtype=node_h.dtype)

        if __debug__:
            Require(node_mask.dtype == torch.bool) | TypeError
            Require(node_mask.shape == node_h.shape[:2]) | ValueError
            Require(node_mask.device == node_h.device) | ValueError
            _require_real_rows(node_mask)

        real_rows = node_mask.unsqueeze(-1)
        count = node_mask.sum(dim=1, keepdim=True).unsqueeze(-1).to(dtype=node_h_fp32.dtype)
        mean = node_h_fp32.masked_fill(~real_rows, value=0.0).sum(dim=1, keepdim=True) / count

        centered = node_h - (self.mean_frac * mean).to(dtype=node_h.dtype)
        return torch.where(real_rows, centered, node_h)
