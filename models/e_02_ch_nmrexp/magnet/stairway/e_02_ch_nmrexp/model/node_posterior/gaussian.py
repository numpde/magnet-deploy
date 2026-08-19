"""
Thin diagonal-Gaussian posterior head for pooled node features.

The caller owns node pooling. This module only maps one feature vector per
sample, `[B, input_dim]`, to posterior parameters `mu` and `logvar`, each
`[B, z_dim]`.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import Tensor, nn

from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ


@dataclass(frozen=True)
class DiagonalGaussianPosteriorConfig:
    """Shape and log-variance bounds for the posterior projection."""

    input_dim: int
    z_dim: int
    logvar_min: float
    logvar_max: float
    logvar_init: float

    def __post_init__(self) -> None:
        Require(is_positive_int(self.input_dim)) | ValueError
        Require(is_positive_int(self.z_dim)) | ValueError
        Require(type(self.logvar_min) in (int, float)) | TypeError
        Require(type(self.logvar_max) in (int, float)) | TypeError
        Require(type(self.logvar_init) in (int, float)) | TypeError
        Require(self.logvar_min <= self.logvar_max) | ValueError
        Require(self.logvar_min <= self.logvar_init <= self.logvar_max) | ValueError


@dataclass(frozen=True, slots=True)
class GaussianPosterior:
    """Diagonal Gaussian posterior parameters with explicit pathwise sampling."""

    mu: Tensor
    logvar: Tensor

    def rsample(self, *, generator: torch.Generator | None = None, eps: Tensor | None = None) -> Tensor:
        """
        Return a reparameterized latent sample.

        The caller owns when sampling is appropriate. Pass `eps` to pin exact
        noise in tests or paired graph/NMR experiments.
        """

        if __debug__:
            Require(self.mu.shape == self.logvar.shape) | ValueError
            Require(self.mu.device == self.logvar.device) | ValueError
            Require(self.mu.dtype == self.logvar.dtype) | TypeError

        if eps is None:
            eps = torch.randn(self.mu.shape, device=self.mu.device, dtype=self.mu.dtype, generator=generator)
        elif __debug__:
            Require(eps.shape == self.mu.shape) | ValueError
            Require(eps.device == self.mu.device) | ValueError
            Require(eps.dtype == self.mu.dtype) | TypeError

        return self.mu + eps * torch.exp(0.5 * self.logvar)


class DiagonalGaussianPosterior(nn.Module):
    """Project pooled features to a bounded diagonal posterior."""

    def __init__(self, config: DiagonalGaussianPosteriorConfig) -> None:
        super().__init__()

        self.config = config
        self.mu = nn.Linear(config.input_dim, config.z_dim, bias=False)
        self.logvar = nn.Linear(config.input_dim, config.z_dim)
        nn.init.zeros_(self.logvar.weight)
        nn.init.constant_(self.logvar.bias, config.logvar_init)

    def forward(self, h: Tensor) -> GaussianPosterior:
        """Return diagonal Gaussian parameters with both tensors `[B, z_dim]`."""

        if __debug__:
            Require(h.is_floating_point()) | TypeError
            Require(h.device == self.mu.weight.device) | ValueError
            h << ℝ[:, self.config.input_dim]

        return GaussianPosterior(
            mu=self.mu(h),
            logvar=self.logvar(h).clamp(self.config.logvar_min, self.config.logvar_max),
        )
