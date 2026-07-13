"""
Set-transformer NMR encoder for e01.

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
from collections.abc import Mapping
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any

import torch
from torch import Tensor, nn

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.data.nmr_schema import NMR_NUMERIC_FIELD_ORDER
from magnet.stairway.e_01_jvae_nmrexp.model.transformer import (
    RMSNormSDPASwiGLUBlock,
    RMSNormSDPASwiGLUConfig,
)
from magnet.utils.files import resolve_path
from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32

NMR_NUMERIC_FIELD_WIDTHS = {
    "shift_lo": 1,
    "shift_hi": 1,
    "integral": 1,
    "mhz": 1,
    "j_vals": "j_slots",
}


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
    nuc_vocab_size: int
    solvent_vocab_size: int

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
            "nuc_vocab_size",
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
    """
    Return normalized replacements for original collated NMR numeric fields.

    The pretrain artifact stores center/scale for raw collator fields, not for
    model-derived features. `forward()` therefore returns replacement tensors
    for `shift_lo`, `shift_hi`, `integral`, `mhz`, and `j_vals`; the encoder
    overlays those into the NMR mapping before computing midpoint/width.
    """

    def __init__(self, *, path: str | None, j_slots: int) -> None:
        super().__init__()

        self.j_slots = j_slots
        widths = {
            name: (j_slots if width == "j_slots" else width)
            for (name, width) in NMR_NUMERIC_FIELD_WIDTHS.items()
        }

        centers = { name: torch.zeros(width) for (name, width) in widths.items() }
        scales = { name: torch.ones(width) for (name, width) in widths.items() }

        if path is not None:
            payload_path = resolve_path(Path(path), base=PATHS.PACKAGE_ROOT)
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
            class_name = self.__class__.__name__

            Require(type(payload) is dict) | TypeError(
                f"{class_name}: expected JSON object, but "
                f"payload_type = {type(payload).__name__}, {payload_path = }",
            )
            required_members = {"kind", "field_order", "fields"}
            Require(required_members <= set(payload)) | KeyError(
                f"{class_name}: missing artifact members, but "
                f"missing_members = {tuple(sorted(required_members - set(payload)))!r}, "
                f"{payload_path = }",
            )
            Require(payload["kind"] == "nmr_numeric_trafo.v1") | ValueError(
                f"{class_name}: unexpected artifact kind, but "
                f"kind = {payload['kind']!r}, {payload_path = }",
            )
            Require(type(payload["field_order"]) is list) | TypeError(
                f"{class_name}: expected field_order list, but "
                f"field_order = {payload['field_order']!r}, {payload_path = }",
            )
            Require(tuple(payload["field_order"]) == NMR_NUMERIC_FIELD_ORDER) | ValueError(
                f"{class_name}: unexpected field_order, but "
                f"field_order = {payload['field_order']!r}, {payload_path = }",
            )

            artifact_fields = payload["fields"]
            Require(type(artifact_fields) is dict) | TypeError(
                f"{class_name}: expected fields object, but "
                f"fields_type = {type(artifact_fields).__name__}, {payload_path = }",
            )
            Require(set(artifact_fields) == set(NMR_NUMERIC_FIELD_ORDER)) | ValueError(
                f"{class_name}: fields must match field_order, but "
                f"field_names = {tuple(artifact_fields)!r}, {payload_path = }",
            )

            for name in NMR_NUMERIC_FIELD_ORDER:
                field_artifact = artifact_fields[name]
                Require(type(field_artifact) is dict) | TypeError(
                    f"{class_name}: expected {name} object, but "
                    f"field_type = {type(field_artifact).__name__}, {payload_path = }",
                )
                Require({"center", "scale"} <= set(field_artifact)) | KeyError(
                    f"{class_name}: {name} requires center and scale, but "
                    f"field_names = {tuple(field_artifact)!r}, {payload_path = }",
                )

            def artifact_vector(name: str, member: str) -> Tensor:
                values = artifact_fields[name][member]
                expected_width = widths[name]

                Require(type(values) is list) | TypeError(
                    f"{class_name}: expected {name}.{member} list, but "
                    f"values = {values!r}, {payload_path = }",
                )
                Require(len(values) == expected_width) | ValueError(
                    f"{class_name}: unexpected {name}.{member} width, "
                    f"but {expected_width = }, actual_width = {len(values)}, {payload_path = }",
                )
                Require(all(type(value) in (float, int) for value in values)) | TypeError(
                    f"{class_name}: expected numeric {name}.{member}, but "
                    f"values = {values!r}, {payload_path = }",
                )
                Require(
                    all((type(value) is int) or isfinite(value) for value in values),
                ) | ValueError(
                    f"{class_name}: expected finite {name}.{member}, but "
                    f"values = {values!r}, {payload_path = }",
                )
                float32_max = torch.finfo(torch.float32).max
                Require(all(abs(value) <= float32_max for value in values)) | ValueError(
                    f"{class_name}: {name}.{member} exceeds float32 range, but "
                    f"values = {values!r}, {payload_path = }",
                )

                vector = torch.tensor(values, dtype=torch.float32)

                if member == "scale":
                    Require(bool((vector > 0).all().item())) | ValueError(
                        f"{class_name}: expected positive {name}.scale, but "
                        f"values = {values!r}, {payload_path = }",
                    )

                return vector

            for name in NMR_NUMERIC_FIELD_ORDER:
                centers[name] = artifact_vector(name, "center")
                scales[name] = artifact_vector(name, "scale")

        for name in NMR_NUMERIC_FIELD_ORDER:
            self.register_buffer(f"{name}_center", centers[name].reshape(1, 1, -1))
            self.register_buffer(f"{name}_scale", scales[name].reshape(1, 1, -1))

    def require_matching_checkpoint_buffers(
            self,
            state_dict: Mapping[str, Tensor],
            *,
            source: str | Path,
    ) -> None:
        """Reject checkpoint buffers that would replace configured normalization."""

        expected = self.state_dict()
        class_name = self.__class__.__name__

        Require(set(state_dict) == set(expected)) | ValueError(
            f"{class_name}: checkpoint normalization fields differ, but "
            f"checkpoint_fields = {tuple(state_dict)!r}, {source = }",
        )

        for name, expected_value in expected.items():
            value = state_dict[name]
            Require(isinstance(value, Tensor)) | TypeError(
                f"{class_name}: expected checkpoint tensor, but {name = }, {source = }",
            )
            Require(torch.equal(value, expected_value)) | ValueError(
                f"{class_name}: checkpoint and configured normalization differ, "
                f"but {name = }, configured_shape = {tuple(expected_value.shape)}, "
                f"configured_dtype = {expected_value.dtype}, "
                f"checkpoint_shape = {tuple(value.shape)}, "
                f"checkpoint_dtype = {value.dtype}, {source = }",
            )

    def forward(self, nmr: Mapping[str, Tensor]) -> dict[str, Tensor]:
        """Return normalized replacements for the raw numeric NMR fields."""

        normalized = { }

        for name in NMR_NUMERIC_FIELD_ORDER:
            value = nmr[name]
            center = getattr(self, f"{name}_center")
            scale = getattr(self, f"{name}_scale")

            # Collated values may be fp16 for storage/RSS. Apply the learned
            # affine input transform in the model buffer dtype instead of
            # quantizing center/scale down to the raw batch dtype.
            normalized[name] = (value.to(dtype=center.dtype) - center) / scale

        return normalized


class NMRSetTransformerEncoder(nn.Module):
    """
    Encode padded NMR peak sets into contextual peak tokens.

    The caller is responsible for moving batch tensors to the model device.
    Value tensors may be compact fp16 from the collator; the encoder casts them
    to the parameter dtype before projection. ID tensors are cast to
    `torch.long` at the embedding boundary.

    Input fields match the e01 collator:
      values: `shift_lo`, `shift_hi`, `integral`, `j_vals`, `mhz`
      ids:    `mult_ids`, `nuc_ids`, `solvent_ids`
      mask:   active-peak mask `[B, N]`
    """

    def __init__(self, config: NMRSetTransformerEncoderConfig) -> None:
        super().__init__()

        self.config = config

        # `to_numeric_features(...)` emits four scalar peak channels
        # (shift midpoint, shift width, integral, spectrometer MHz),
        # followed by the fixed-width J-coupling vector.
        numeric_peak_feature_dim = 4 + config.j_slots

        embedding_dim = (
            config.hidden_dim
            + config.mult_embedding_dim
            + config.nuc_embedding_dim
            + config.solvent_embedding_dim
        )

        self.nmr_numeric_normalizer = NMRNumericNormalizer(**config.numeric_normalization, j_slots=config.j_slots)
        self.numeric_peak_projection = nn.Linear(numeric_peak_feature_dim, config.hidden_dim)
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

    @staticmethod
    def to_numeric_features(nmr: Mapping[str, Tensor]) -> Tensor:
        """
        Return model numeric features `[B, P, 4 + j_slots]`.

        The inputs may already be normalized raw fields. Midpoint and width are
        derived here so the normalizer can stay tied to the original collator
        contract rather than to one model feature recipe.
        """

        return torch.cat(
            (
                0.5 * (nmr["shift_lo"] + nmr["shift_hi"]),
                nmr["shift_hi"] - nmr["shift_lo"],
                nmr["integral"],
                nmr["mhz"],
                nmr["j_vals"],
            ),
            dim=-1,
        )

    def forward(self, nmr: Mapping[str, Tensor], mask: Tensor) -> Tensor:
        """
        Encode collated NMR tensors into contextual peak tokens.

        `mask` marks real peak rows. Empty spectra are rejected here because
        self-attention over an all-padding spectrum has no meaningful content.
        """

        compute_dtype = self.numeric_peak_projection.weight.dtype

        (batch_size, n_peaks, _) = nmr["shift_lo"].shape

        if __debug__:
            Require(n_peaks >= 1) | ValueError(f"{n_peaks=}")
            nmr["j_vals"] << ℝ[batch_size, n_peaks, self.config.j_slots]
            mask << ℝ[batch_size, n_peaks]
            Require(mask.dtype == torch.bool) | TypeError(f"{mask.dtype=}")
            _require_one_active_peak_per_sample(mask)

        nmr = { **nmr, **self.nmr_numeric_normalizer(nmr), }

        numeric_features = self.to_numeric_features(nmr).to(dtype=compute_dtype)
        numeric_tokens = self.numeric_peak_projection(numeric_features)

        embedded_features = torch.cat(
            (
                numeric_tokens,
                self.multiplicity_embedding(nmr["mult_ids"].to(dtype=torch.long)),
                self.nucleus_embedding(nmr["nuc_ids"].to(dtype=torch.long)),
                self.solvent_embedding(nmr["solvent_ids"].to(dtype=torch.long)),
            ),
            dim=-1,
        )

        peak_tokens = self.peak_feature_norm(self.peak_feature_projection(embedded_features))

        encoded_peak_tokens = self.peak_token_encoder(peak_tokens, token_mask=mask)

        return encoded_peak_tokens


def test():
    """Smoke-test the collator-shaped NMR tensor contract."""

    batch_size = 2
    n_peaks = 4
    j_slots = 3

    config = NMRSetTransformerEncoderConfig(
        hidden_dim=32,
        num_heads=4,
        num_layers=1,
        j_slots=j_slots,
        mult_vocab_size=8,
        nuc_vocab_size=4,
        solvent_vocab_size=6,
        mult_embedding_dim=4,
        nuc_embedding_dim=3,
        solvent_embedding_dim=3,
        ffn_mult=4,
        ffn_type="swiglu",
        with_bias=False,
        dropout=0.0,
        numeric_normalization={ "path": None },
    )
    model = NMRSetTransformerEncoder(config)
    model.train(True)

    mask = torch.tensor(
        [
            [True, True, True, False],
            [True, False, False, False],
        ],
        dtype=torch.bool,
    )

    nmr = {
        "shift_lo": torch.rand(batch_size, n_peaks, 1),
        "shift_hi": torch.rand(batch_size, n_peaks, 1) + 1.0,
        "integral": torch.rand(batch_size, n_peaks, 1),
        "j_vals": torch.rand(batch_size, n_peaks, j_slots),
        "mhz": torch.full((batch_size, n_peaks, 1), 400.0),
        "mult_ids": torch.randint(config.mult_vocab_size, (batch_size, n_peaks), dtype=torch.int16),
        "nuc_ids": torch.randint(config.nuc_vocab_size, (batch_size, n_peaks), dtype=torch.int16),
        "solvent_ids": torch.randint(config.solvent_vocab_size, (batch_size, n_peaks), dtype=torch.int16),
    }

    out = model(nmr=nmr, mask=mask)

    assert tuple(out.shape) == (batch_size, n_peaks, config.hidden_dim)
    assert torch.isfinite(out).all()


if __name__ == "__main__":
    test()
