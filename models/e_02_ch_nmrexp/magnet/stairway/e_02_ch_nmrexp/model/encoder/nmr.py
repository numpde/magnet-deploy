"""
Set-transformer NMR encoder for e02.

The encoder consumes the collator's padded peak tensors directly and emits a
contextual peak-token table:

    peak_h: [B, P, hidden_dim]

`P` remains the peak row axis throughout this module. That is the useful model
boundary: the mask is `[B, P]`, peak features are `[B, P, *]`, and downstream
peak-to-atom cross-attention can read peaks without knowing attention-head
layout.

Pooling and posterior projection belong downstream, where the graph and NMR
paths share the same node-level machinery.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import torch
from torch import Tensor, nn

from magnet import PATHS
from magnet.stairway.e_02_ch_nmrexp.data.nmr_schema import (
    NMR_STATUS_INVALID,
    NMR_STATUS_MISSING,
    NMR_STATUS_OBSERVED,
)
from magnet.stairway.e_02_ch_nmrexp.data.nmr_numeric_contract import (
    NMR_NUMERIC_FIELD_SPECS,
    validated_normalizer_matrices,
)
from magnet.stairway.e_02_ch_nmrexp.model.transformer import (
    RMSNormSDPASwiGLUBlock,
    RMSNormSDPASwiGLUConfig,
)
from magnet.utils.files import resolve_path
from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32

def _require_one_active_peak_per_sample(mask: Tensor) -> None:
    """
    Enforce the non-empty attention contract without synchronizing CUDA tensors.

    `mask.any(...).all()` is data-dependent. On CUDA, routing it through Python
    bool/`Require` would force a device-to-host sync every batch. The async
    assertion preserves fail-fast behavior for an invariant that should already
    be guaranteed by data preparation; if it fails on CUDA, the process should
    be restarted after the device assertion.
    """

    has_active_peak = mask.any(dim=1).all()

    if mask.is_cuda:
        torch._assert_async(has_active_peak)
    else:
        Require(has_active_peak) | AssertionError("NMR encoder requires at least one active peak per sample")


@dataclass(frozen=True)
class NMRSetTransformerEncoderConfig:
    """
    Shape and vocabulary contract for the set-transformer NMR encoder.

    The collator owns feature names and compact NumPy dtypes; this config owns
    only model geometry and embedding table sizes. Integer fields are required
    to be plain Python ints so booleans cannot masquerade as layer counts or
    widths.
    """

    hidden_dim: int
    num_heads: int
    num_layers: int
    j_slots: int

    mult_vocab_size: int
    solvent_vocab_size: int
    nucleus_labels: Sequence[str]

    mult_embedding_dim: int
    nuc_embedding_dim: int
    solvent_embedding_dim: int
    ffn_mult: int
    ffn_type: str
    with_bias: bool
    dropout: float
    numeric_normalization: Mapping[str, Any]

    def __post_init__(self) -> None:
        """Validate the closed config contract once, before modules are built."""

        for name in (
            "hidden_dim",
            "num_heads",
            "j_slots",
            "mult_vocab_size",
            "solvent_vocab_size",
            "mult_embedding_dim",
            "nuc_embedding_dim",
            "solvent_embedding_dim",
            "ffn_mult",
        ):
            value = getattr(self, name)
            Require(is_positive_int(value)) | ValueError(f"{name}={value!r}")

        Require(type(self.num_layers) is int and self.num_layers >= 0) | ValueError(f"{self.num_layers=}")
        Require(self.hidden_dim % self.num_heads == 0) | ValueError(f"{self.hidden_dim=} {self.num_heads=}")
        Require(self.ffn_type == "swiglu") | ValueError(f"{self.ffn_type=}")
        Require(type(self.with_bias) is bool) | TypeError(f"{self.with_bias=}")
        Require(type(self.dropout) in (int, float) and 0.0 <= self.dropout < 1.0) | ValueError(f"{self.dropout=}")
        Require(set(self.numeric_normalization.keys()) == { "path" }) | ValueError
        Require(
            (self.numeric_normalization["path"] is None) or
            (type(self.numeric_normalization["path"]) is str),
        ) | TypeError
        Require(isinstance(self.nucleus_labels, Sequence) and not isinstance(self.nucleus_labels, str)) | TypeError
        Require(len(self.nucleus_labels) >= 1) | ValueError
        Require(all(type(label) is str for label in self.nucleus_labels)) | TypeError
        Require(len(set(self.nucleus_labels)) == len(self.nucleus_labels)) | ValueError

    @property
    def nuc_vocab_size(self) -> int:
        """Return the nucleus embedding size implied by model label order."""

        return len(self.nucleus_labels)


class _IdentityPeakTokenEncoder(nn.Module):
    """Adapter for the explicit `num_layers=0` no self-attention configuration."""

    def forward(self, tokens: Tensor, *, token_mask: Tensor | None = None) -> Tensor:
        """Return peak tokens unchanged while matching the local encoder API."""

        del token_mask
        return tokens


class _PeakTokenEncoder(nn.Module):
    """
    Contextualize padded NMR peak tokens with local RMSNorm/SDPA/SwiGLU blocks.

    Input: `tokens [B, P, hidden_dim]` and `token_mask [B, P]`.
    Output: contextual peak tokens `[B, P, hidden_dim]`.
    """

    def __init__(self, config: NMRSetTransformerEncoderConfig) -> None:
        super().__init__()

        self.layers = nn.ModuleList(
            [
                RMSNormSDPASwiGLUBlock(
                    RMSNormSDPASwiGLUConfig(
                        hidden_dim=config.hidden_dim,
                        num_query_heads=config.num_heads,
                        num_kv_heads=config.num_heads,
                        ffn_dim=config.ffn_mult * config.hidden_dim,
                        dropout=config.dropout,
                        with_bias=config.with_bias,
                    ),
                )
                for _ in range(config.num_layers)
            ],
        )

    def forward(self, tokens: Tensor, *, token_mask: Tensor) -> Tensor:
        """Return contextual peak tokens; padded rows are never visible as keys."""

        for layer in self.layers:
            tokens = layer(tokens, token_mask=token_mask)

        return tokens


class NMRNumericNormalizer(nn.Module):
    """Normalize observed semantic measurements with compatible nucleus rows."""

    def __init__(
            self,
            *,
            path: str | None,
            nucleus_labels: Sequence[str],
            j_slots: int,
    ) -> None:
        super().__init__()
        nucleus_labels = tuple(nucleus_labels)
        nuc_vocab_size = len(nucleus_labels)
        widths = {
            name: (j_slots if spec["width"] == "j_slots" else spec["width"])
            for (name, spec) in NMR_NUMERIC_FIELD_SPECS.items()
        }
        centers = {name: torch.zeros((nuc_vocab_size, width)) for (name, width) in widths.items()}
        scales = {name: torch.ones((nuc_vocab_size, width)) for (name, width) in widths.items()}

        if path is not None:
            payload_path = Path(resolve_path(Path(path), base=PATHS.PACKAGE_ROOT))
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            matrices = validated_normalizer_matrices(
                payload,
                nucleus_labels=nucleus_labels,
                j_slots=j_slots,
            )

            for name in widths:
                centers[name] = torch.tensor(matrices[name]["center"], dtype=torch.float32)
                scales[name] = torch.tensor(matrices[name]["scale"], dtype=torch.float32)

        for name in widths:
            self.register_buffer(f"{name}_center", centers[name])
            self.register_buffer(f"{name}_scale", scales[name])

    def forward(self, nmr: Mapping[str, Tensor]) -> dict[str, Tensor]:
        nuc_ids = nmr["nuc_ids"].to(dtype=torch.long)
        values = {
            "midpoint": 0.5 * (nmr["shift_lo"] + nmr["shift_hi"]),
            "width": nmr["shift_hi"] - nmr["shift_lo"],
            "integral": nmr["integral"],
            "mhz": nmr["mhz"],
            "j_vals": nmr["j_vals"],
        }
        return {
            name: (
                value.to(dtype=getattr(self, f"{name}_center").dtype)
                - getattr(self, f"{name}_center")[nuc_ids]
            ) / getattr(self, f"{name}_scale")[nuc_ids]
            for (name, value) in values.items()
        }


class TaggedNumericField(nn.Module):
    """Route observed numbers and unavailable-state embeddings through disjoint paths."""

    def __init__(self, *, value_width: int, hidden_dim: int, per_value_status: bool) -> None:
        super().__init__()
        self.per_value_status = per_value_status
        self.value_projection = nn.Linear(value_width, hidden_dim, bias=False)
        self.missing_token = nn.Parameter(torch.empty(hidden_dim))
        self.invalid_token = nn.Parameter(torch.empty(hidden_dim))
        nn.init.normal_(self.missing_token)
        nn.init.normal_(self.invalid_token)

    def forward(self, values: Tensor, status: Tensor) -> Tensor:
        observed = status == NMR_STATUS_OBSERVED
        safe_values = torch.where(observed if self.per_value_status else observed.unsqueeze(-1), values, 0.0)
        numeric = self.value_projection(safe_values)
        state_tokens = (
            (status == NMR_STATUS_MISSING).unsqueeze(-1) * self.missing_token
            + (status == NMR_STATUS_INVALID).unsqueeze(-1) * self.invalid_token
        )

        if self.per_value_status:
            return numeric + state_tokens.sum(dim=-2)

        return numeric + state_tokens


class NMRSetTransformerEncoder(nn.Module):
    """
    Encode padded NMR peak sets into contextual peak tokens.

    The caller is responsible for moving batch tensors to the model device.
    Value tensors may be compact fp16 from the collator; the encoder casts them
    to the parameter dtype before projection. ID tensors are cast to
    `torch.long` at the embedding boundary.

    Input fields match the e02 collator:
      values: `shift_lo`, `shift_hi`, `integral`, `j_vals`, `mhz`
      state:  `shift_status`, `integral_status`, `j_status`, `mhz_status`
      ids:    `mult_ids`, `nuc_ids`, `solvent_ids`
      mask:   active-peak mask `[B, N]`
    """

    def __init__(self, config: NMRSetTransformerEncoderConfig) -> None:
        super().__init__()

        self.config = config

        embedding_dim = (
            config.hidden_dim
            + config.mult_embedding_dim
            + config.nuc_embedding_dim
            + config.solvent_embedding_dim
        )

        self.nmr_numeric_normalizer = NMRNumericNormalizer(
            **config.numeric_normalization,
            nucleus_labels=config.nucleus_labels,
            j_slots=config.j_slots,
        )
        self.shift_field = TaggedNumericField(value_width=2, hidden_dim=config.hidden_dim, per_value_status=False)
        self.integral_field = TaggedNumericField(value_width=1, hidden_dim=config.hidden_dim, per_value_status=False)
        self.mhz_field = TaggedNumericField(value_width=1, hidden_dim=config.hidden_dim, per_value_status=False)
        self.j_field = TaggedNumericField(value_width=config.j_slots, hidden_dim=config.hidden_dim, per_value_status=True)
        self.multiplicity_embedding = nn.Embedding(config.mult_vocab_size, config.mult_embedding_dim)
        self.nucleus_embedding = nn.Embedding(config.nuc_vocab_size, config.nuc_embedding_dim)
        self.solvent_embedding = nn.Embedding(config.solvent_vocab_size, config.solvent_embedding_dim)

        self.peak_feature_projection = nn.Linear(embedding_dim, config.hidden_dim)
        self.peak_feature_norm = RMSNormFp32(config.hidden_dim, eps=1e-6)
        self.peak_token_encoder = self._make_peak_token_encoder(config)

    @staticmethod
    def _make_peak_token_encoder(config: NMRSetTransformerEncoderConfig) -> nn.Module:
        """Build the self-attention tower over peak tokens, or identity for zero layers."""

        if config.num_layers == 0:
            return _IdentityPeakTokenEncoder()

        return _PeakTokenEncoder(config)

    def project_peak_features(self, nmr: Mapping[str, Tensor]) -> Tensor:
        """Project collated NMR fields into pre-contextual peak features."""

        compute_dtype = self.shift_field.value_projection.weight.dtype

        (batch_size, n_peaks, _) = nmr["shift_lo"].shape

        if __debug__:
            Require(n_peaks >= 1) | ValueError(f"{n_peaks=}")
            Require(tuple(nmr["j_vals"].shape) == (batch_size, n_peaks, self.config.j_slots)) | ValueError

        normalized = {
            name: value.to(dtype=compute_dtype)
            for (name, value) in self.nmr_numeric_normalizer(nmr).items()
        }
        numeric_tokens = sum((
            self.shift_field(
                torch.cat((normalized["midpoint"], normalized["width"]), dim=-1),
                nmr["shift_status"],
            ),
            self.integral_field(normalized["integral"], nmr["integral_status"]),
            self.mhz_field(normalized["mhz"], nmr["mhz_status"]),
            self.j_field(normalized["j_vals"], nmr["j_status"]),
        ))

        embedded_features = torch.cat(
            (
                numeric_tokens,
                self.multiplicity_embedding(nmr["mult_ids"].to(dtype=torch.long)),
                self.nucleus_embedding(nmr["nuc_ids"].to(dtype=torch.long)),
                self.solvent_embedding(nmr["solvent_ids"].to(dtype=torch.long)),
            ),
            dim=-1,
        )

        return self.peak_feature_norm(self.peak_feature_projection(embedded_features))

    def contextualize_peak_features(self, peak_features: Tensor, mask: Tensor) -> Tensor:
        """Contextualize projected peak features under the supplied active-peak mask."""

        if __debug__:
            Require(peak_features.ndim == 3) | ValueError(f"{peak_features.shape=}")
            (batch_size, n_peaks, hidden_dim) = peak_features.shape
            Require(hidden_dim == self.config.hidden_dim) | ValueError(f"{hidden_dim=}")
            mask << ℝ[batch_size, n_peaks]
            Require(mask.dtype == torch.bool) | TypeError(f"{mask.dtype=}")
            _require_one_active_peak_per_sample(mask)

        return self.peak_token_encoder(peak_features, token_mask=mask)

    def forward(self, nmr: Mapping[str, Tensor], mask: Tensor) -> Tensor:
        """
        Encode collated NMR tensors into contextual peak tokens.

        `mask` marks real peak rows. Empty spectra are rejected here because
        self-attention over an all-padding spectrum has no meaningful content.
        """

        return self.contextualize_peak_features(self.project_peak_features(nmr), mask)
