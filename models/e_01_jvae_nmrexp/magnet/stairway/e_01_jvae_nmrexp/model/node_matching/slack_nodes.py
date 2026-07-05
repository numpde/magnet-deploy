"""
Trainable target signatures for padded positions in node matching.

The real target nodes come from the molecular-GNN path. Fixed-width matching tables also
contain padding locations; those padding locations should not be matched to a
single hard-coded zero vector. `SlackNodeBank` gives each padded target
location trainable slack signatures, so the student can learn useful
"non-atom" outputs without competing against real atoms.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F
from torch import Tensor, nn

from magnet.utils.misc import Require, is_positive_int


@dataclass(frozen=True)
class SlackNodeBankConfig:
    """
    Closed shape contract for a slack-node bank.

    `matching_width` is the dense target width `M`: the number of columns in
    the square node-assignment table. In a sample with fewer than `M` real
    graph nodes, the remaining target columns are slack columns.
    `choices_per_slot` controls how many trainable alternatives each slack
    column admits before the objective reduces them by softmin.
    """

    matching_width: int
    signature_dim: int
    choices_per_slot: int
    init_std: float

    def __post_init__(self) -> None:
        Require(is_positive_int(self.matching_width)) | ValueError(f"{self.matching_width=}")
        Require(is_positive_int(self.signature_dim)) | ValueError(f"{self.signature_dim=}")
        Require(is_positive_int(self.choices_per_slot)) | ValueError(f"{self.choices_per_slot=}")
        Require(type(self.init_std) in (int, float)) | TypeError(f"{self.init_std=}")
        Require(self.init_std > 0.0) | ValueError(f"{self.init_std=}")


class SlackNodeBank(nn.Module):
    """
    Parameter owner for slack target signatures.

    `signatures[j, k]` is slack choice `k` for dense target location `j`.

    `choices_per_slot=1` is the simple case: one trainable slack signature per
    target location, with responsibilities fixed to one. `choices_per_slot>1`
    lets each padded target location choose among several admissible slack
    prototypes while keeping the choice differentiable.

    Args:
        config: Shape and initialization contract for this slack bank.
    """

    def __init__(self, config: SlackNodeBankConfig) -> None:
        super().__init__()

        self.config = config

        self.signatures = nn.Parameter(torch.empty(
            config.matching_width,
            config.choices_per_slot,
            config.signature_dim,
        ))
        nn.init.normal_(self.signatures, mean=0.0, std=config.init_std)

    def regularization(self) -> dict[str, Tensor]:
        """
        Return unweighted penalties for the trainable slack signatures.

        `prototype_norm` is the mean squared slack-signature value over
        `[matching_width, choices_per_slot, signature_dim]`.

        `prototype_repulsion` is present only for `choices_per_slot > 1`. It
        normalizes signatures along `signature_dim` and penalizes squared
        off-diagonal cosine similarity within each target location. That
        discourages the K choices for the same location from collapsing to the
        same prototype; it does not repel signatures across different target
        locations.
        """

        reg = {
            "prototype_norm": self.signatures.square().mean(),
        }

        if self.config.choices_per_slot > 1:
            z = F.normalize(self.signatures, dim=-1)
            sim = torch.einsum("mkd,mld->mkl", z, z)
            # Keep the ordered off-diagonal objective without materializing an
            # eye mask or gathering a boolean-indexed copy of `sim`.
            sim2 = sim.square()
            offdiag_sum = sim2.sum() - sim2.diagonal(dim1=-2, dim2=-1).sum()
            reg["prototype_repulsion"] = offdiag_sum / (
                self.config.matching_width
                * self.config.choices_per_slot
                * (self.config.choices_per_slot - 1)
            )

        return reg
