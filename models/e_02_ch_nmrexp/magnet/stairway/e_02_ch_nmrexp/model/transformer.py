"""
Transformer utilities shared by e02 row-table modules.

The NMR peak encoder, peak-to-atom translator, hierarchical node pooler, and
decoder latent side all exchange activations as `[B, T, D]`. Here `T` is a
domain row axis: peaks, candidate nodes, dense graph nodes, or latent slots.
Keeping that axis explicit makes module boundaries readable and keeps masks in
the same shape as the rows they describe.

PyTorch SDPA consumes `[B, H, T, D_h]`. That head-major layout is an attention
kernel detail, so this module owns the conversion helpers and key-visibility
mask helper. Callers stay row-major at their public boundaries, then enter
head-major layout only at the SDPA call.

It also provides the same-width self-attention block used by local encoders:
pre-RMSNorm SDPA, residual update, pre-RMSNorm SwiGLU, residual update.
Modules with their own topology, such as learned-query pooling or
cross-attention, can use `ProjectedSDPA` directly.

Authoritative contracts:

* PyTorch 2.12 `scaled_dot_product_attention` documents Q/K/V as
  `[N, ..., H, L_or_S, E]`, bool masks where True means "participates in
  attention", explicit `dropout_p` handling, backend dispatch, and GQA
  constraints:
  https://docs.pytorch.org/docs/2.12/generated/torch.nn.functional.scaled_dot_product_attention.html
* PyTorch `sdpa_kernel` is the official way to force/check Flash, efficient,
  cuDNN, or math SDPA backend eligibility:
  https://docs.pytorch.org/docs/2.12/generated/torch.nn.attention.sdpa_kernel.html
* FlashAttention is the IO-aware exact-attention kernel family PyTorch SDPA
  dispatches to when the input layout/backend constraints allow it:
  https://arxiv.org/abs/2205.14135
* GQA follows Ainslie et al., where the number of K/V heads lies between MQA
  and ordinary MHA:
  https://arxiv.org/abs/2305.13245
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F
from torch import Tensor, nn

from magnet.utils.misc import Require, is_positive_int
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import RMSNormFp32, SwiGLU


def sdpa_split_heads(x: Tensor, *, num_heads: int, head_dim: int) -> Tensor:
    """
    Move a projected row table into SDPA head-major layout.

    This is a layout adapter, not a semantic transformation. The caller owns
    the row meaning of `T`; SDPA owns the head-major kernel convention.

    Args:
        x: Projected row table `[B, T, num_heads * head_dim]`.
        num_heads: Number of attention heads represented in the projection.
        head_dim: Per-head width.

    Returns:
        Tensor shaped `[B, num_heads, T, head_dim]`.
    """

    if __debug__:
        x << ℝ[:, :, num_heads * head_dim]

    (batch_size, seq_len, _) = x.shape

    return x.view(batch_size, seq_len, num_heads, head_dim).transpose(1, 2)


def sdpa_merge_heads(x: Tensor) -> Tensor:
    """
    Move SDPA output back to row-major layout.

    The transpose makes the tensor strided. The explicit contiguous copy is the
    useful boundary: downstream output projections consume dense `[B, T, D]`
    rows instead of inheriting SDPA's head-major strides.

    Args:
        x: SDPA output `[B, H, T, D_h]`.

    Returns:
        Tensor shaped `[B, T, H * D_h]`, contiguous along the merged feature
        axis before downstream output projections.
    """

    if __debug__:
        x << ℝ[:, :, :, :]

    return x.transpose(1, 2).contiguous().flatten(start_dim=2)


def sdpa_key_visibility_mask(token_mask: Tensor | None) -> Tensor | None:
    """
    Expand key visibility `[B, T]` to SDPA's broadcast mask layout.

    PyTorch SDPA bool masks use True for source positions that participate in
    attention. That is the opposite polarity of `nn.MultiheadAttention`
    key-padding masks, where True marks padding. Keep this helper as the single
    polarity boundary.

    Args:
        token_mask: Optional bool mask where True means "this source token may
            be read as a key/value".

    Returns:
        `None`, or a bool mask `[B, 1, 1, T]` broadcastable over heads and
        query positions.
    """

    if token_mask is None:
        return None

    # Expand only over query and head axes; row-validity semantics belong to
    # the caller.
    return token_mask[:, None, None, :]


class ProjectedSDPA(nn.Module):
    """
    Q/K/V projection wrapper around PyTorch SDPA for row-major token tables.

    This is the reusable attention site below a transformer block. It projects
    query, key, and value tables, enters SDPA's head-major layout, applies
    attention, then returns to the caller's row-major layout. It does not own
    normalization, residual updates, or FFNs; those belong to the surrounding
    module because learned-query pooling, cross-attention, and self-attention
    have different residual semantics.

    Args:
        hidden_dim: Width of query/key/value rows and output rows.
        num_query_heads: Number of Q heads.
        num_kv_heads: Number of K/V heads. Equal to `num_query_heads` gives
            ordinary MHA; a smaller divisor gives GQA.
        dropout: Train-time SDPA dropout probability.
        with_bias: Whether Q/K/V/O projections use bias.

    Forward Args:
        query: Query row table `[B, Q, hidden_dim]`.
        key: Key row table `[B, K, hidden_dim]`.
        value: Value row table `[B, K, hidden_dim]`.
        key_mask: Optional bool visibility mask `[B, K]`, where True marks
            keys/values that may participate in attention.

    Returns:
        Attention output `[B, Q, hidden_dim]`.
    """

    def __init__(
            self,
            *,
            hidden_dim: int,
            num_query_heads: int,
            num_kv_heads: int,
            dropout: float,
            with_bias: bool,
    ) -> None:
        super().__init__()

        Require(is_positive_int(hidden_dim)) | ValueError(f"{hidden_dim=}")
        Require(is_positive_int(num_query_heads)) | ValueError(f"{num_query_heads=}")
        Require(is_positive_int(num_kv_heads)) | ValueError(f"{num_kv_heads=}")
        Require(hidden_dim % num_query_heads == 0) | ValueError
        Require(num_query_heads % num_kv_heads == 0) | ValueError
        Require(type(dropout) in (float, int)) | TypeError(f"{dropout=}")
        Require(0.0 <= dropout < 1.0) | ValueError(f"{dropout=}")
        Require(type(with_bias) is bool) | TypeError(f"{with_bias=}")

        self.hidden_dim = hidden_dim
        self.num_query_heads = num_query_heads
        self.num_kv_heads = num_kv_heads
        self.head_dim = hidden_dim // num_query_heads
        self.dropout = float(dropout)

        kv_dim = num_kv_heads * self.head_dim
        self.q_proj = nn.Linear(hidden_dim, hidden_dim, bias=with_bias)
        self.k_proj = nn.Linear(hidden_dim, kv_dim, bias=with_bias)
        self.v_proj = nn.Linear(hidden_dim, kv_dim, bias=with_bias)
        self.o_proj = nn.Linear(hidden_dim, hidden_dim, bias=with_bias)

    def forward(
            self,
            *,
            query: Tensor,
            key: Tensor,
            value: Tensor,
            key_mask: Tensor | None = None,
    ) -> Tensor:
        if __debug__:
            query << ℝ[:, :, self.hidden_dim]
            key << ℝ[:, :, self.hidden_dim]
            value << ℝ[key.shape[0], key.shape[1], self.hidden_dim]
            Require(key.shape[0] == query.shape[0]) | ValueError
            Require(value.shape == key.shape) | ValueError
            Require(query.device == key.device == value.device) | ValueError

            if key_mask is not None:
                key_mask << ℝ[query.shape[0], key.shape[1]]
                Require(key_mask.dtype == torch.bool) | TypeError
                Require(key_mask.device == query.device) | ValueError

        q = sdpa_split_heads(
            self.q_proj(query),
            num_heads=self.num_query_heads,
            head_dim=self.head_dim,
        )

        k = sdpa_split_heads(
            self.k_proj(key),
            num_heads=self.num_kv_heads,
            head_dim=self.head_dim,
        )

        v = sdpa_split_heads(
            self.v_proj(value),
            num_heads=self.num_kv_heads,
            head_dim=self.head_dim,
        )

        out = F.scaled_dot_product_attention(
            q,
            k,
            v,
            attn_mask=sdpa_key_visibility_mask(key_mask),
            dropout_p=(self.dropout if self.training else 0.0),
            enable_gqa=(self.num_kv_heads != self.num_query_heads),
        )

        return self.o_proj(sdpa_merge_heads(out))


@dataclass(frozen=True)
class RMSNormSDPASwiGLUConfig:
    """
    Closed geometry for one same-width self-attention block.

    Args:
        hidden_dim: Token width for both input and output, `x [B, T, hidden_dim]`.
        num_query_heads: Number of Q heads in SDPA.
        num_kv_heads: Number of K/V heads. Equal to `num_query_heads` gives
            ordinary MHA; a smaller divisor gives GQA.
            PyTorch requires Q heads to divide evenly by K/V heads and requires
            K and V to have the same head count.
        ffn_dim: SwiGLU hidden width before projecting back to `hidden_dim`.
        dropout: Train-time dropout used in SDPA and the SwiGLU output.
        with_bias: Whether attention and FFN linear projections use bias.
    """

    hidden_dim: int
    num_query_heads: int
    num_kv_heads: int
    ffn_dim: int
    dropout: float
    with_bias: bool

    def __post_init__(self) -> None:
        for name in ("hidden_dim", "num_query_heads", "num_kv_heads", "ffn_dim"):
            value = getattr(self, name)
            Require(is_positive_int(value)) | ValueError(f"{name}={value!r}")

        Require(self.hidden_dim % self.num_query_heads == 0) | ValueError
        Require(self.num_query_heads % self.num_kv_heads == 0) | ValueError
        Require(type(self.dropout) in (float, int)) | TypeError(f"{self.dropout=}")
        Require(0.0 <= self.dropout < 1.0) | ValueError(f"{self.dropout=}")
        Require(type(self.with_bias) is bool) | TypeError(f"{self.with_bias=}")


class RMSNormSDPASwiGLUBlock(nn.Module):
    """
    Same-width pre-norm self-attention block for token tables.

    The block keeps the caller's table shape unchanged: `[B, T, D]` in,
    `[B, T, D]` out. It supports full-head attention and GQA through
    `num_kv_heads`, and uses explicit SDPA instead of `nn.MultiheadAttention`
    so backend-sensitive layout and mask semantics stay visible in code.

    Backend policy:

    * Full-head masked attention is used for padded source tables such as NMR
      peaks. On PyTorch 2.12/CUDA, it can use an efficient masked SDPA
      backend.
    * Unmasked GQA is used for dense slot tables. It keeps K/V width smaller
      while staying FlashAttention-compatible.
    * Masked GQA is intentionally not a target here. PyTorch documents GQA as
      experimental and backend-limited, and our torch 2.12 proart tests showed
      masked GQA falling back to math SDPA.
    * SDPA applies dropout according to `dropout_p`, not module `.training`
      state. The forward path therefore passes `0.0` explicitly in eval mode.

    Args:
        config: Closed block geometry and projection policy.

    Forward Args:
        x: Token table `[B, T, hidden_dim]`.
        token_mask: Optional bool mask `[B, T]`, where True marks tokens that
            may be used as keys/values. This is not a row-validity transform:
            padded query rows are still updated, so callers that care about
            row validity must keep carrying their mask downstream.

    Returns:
        Updated token table `[B, T, hidden_dim]`.
    """

    def __init__(self, config: RMSNormSDPASwiGLUConfig) -> None:
        super().__init__()

        self.config = config

        self.attn_norm = RMSNormFp32(config.hidden_dim, eps=1e-6)

        self.attn = ProjectedSDPA(
            hidden_dim=config.hidden_dim,
            num_query_heads=config.num_query_heads,
            num_kv_heads=config.num_kv_heads,
            dropout=config.dropout,
            with_bias=config.with_bias,
        )

        self.ffn_norm = RMSNormFp32(config.hidden_dim, eps=1e-6)

        self.ffn = SwiGLU(
            config.hidden_dim,
            hidden_dim=config.ffn_dim,
            out_dim=config.hidden_dim,
            dropout=config.dropout,
            bias=config.with_bias,
            multiple_of=None,
        )

    def forward(self, x: Tensor, *, token_mask: Tensor | None = None) -> Tensor:
        if __debug__:
            x << ℝ[:, :, self.config.hidden_dim]

        attn_in = self.attn_norm(x)

        x = x + self.attn(
            query=attn_in,
            key=attn_in,
            value=attn_in,
            key_mask=token_mask,
        )

        return x + self.ffn(self.ffn_norm(x))
