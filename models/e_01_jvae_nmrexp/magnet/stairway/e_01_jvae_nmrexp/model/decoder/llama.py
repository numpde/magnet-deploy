"""
GRIMACE token decoder conditioned by explicit latent-side sources.

This is a Llama-style decoder-only token tower with an extra latent side:
configured `encoder_hidden_states[...]` tensors are converted into per-layer
cross-attention K/V memory, cached during generation, and consumed by every
decoder block.

This decoder owns the GRIMACE token tower and only the GRIMACE token tower:
- inputs are token ids, not arbitrary `inputs_embeds`;
- labels/loss are owned outside the model;
- conditioning sources are exactly the configured latent-side branch sources;
- generation support must preserve the nested conditioning tensors across beam
  expansion and cache reordering.
"""

from collections.abc import Mapping as AbcMapping
from types import NoneType
from typing import Optional, Tuple, Union, List, Mapping, Any

import torch
import torch.nn as nn
import torch.nn.functional as F
from transformers import PreTrainedModel, PretrainedConfig, GenerationMixin
from transformers.cache_utils import Cache, StaticCache
from transformers.cache_utils import DynamicCache
from transformers.masking_utils import create_causal_mask
from transformers.modeling_outputs import CausalLMOutputWithCrossAttentions

from magnet.stairway.e_01_jvae_nmrexp.model.decoder.latent_side import latent_side_from_config
from magnet.twig2 import get_logger
from magnet.utils.misc import Require, once
from magnet.utils.shape import R as ℝ
from magnet.utils.torch import DynamicCacheWithExtras, SwiGLU, RMSNormFp32

log = get_logger("magnet")

LATENT_CONDITIONING_CACHE_KEY = "latent_conditioning"
LATENT_OWNER_CACHE_KEY = "latent_owner"

# =============================================================================
# 0. Utils
# =============================================================================

def coalesce(*args):
    """Return the first non-None value; used for HF-style optional overrides."""
    for arg in args:
        if arg is not None:
            return arg

    return None


def require_on_device(x: Optional[torch.Tensor], *, device: torch.device, name: str) -> None:
    """Boundary check for tensors supplied by the caller or generation stack."""
    if x is not None:
        if __debug__:
            Require(isinstance(x, torch.Tensor)) | TypeError
            Require(x.device == device) | ValueError


def require_decoder_conditioning_on_device(
        conditioning: Mapping[str, torch.Tensor] | None,
        *,
        device: torch.device,
        source_names: frozenset[str],
) -> None:
    """Require all latent-conditioning tensors to live on the decoder device."""
    if __debug__:
        Require(isinstance(conditioning, Mapping)) | TypeError

    for source_name in source_names:
        if __debug__:
            Require(source_name in conditioning) | KeyError
        require_on_device(conditioning[source_name], device=device, name=f"encoder_hidden_states[{source_name!r}]")


def _reorder_latent_owner(state: Mapping[str, torch.Tensor], beam_idx: torch.LongTensor) -> dict[str, torch.Tensor]:
    return {
        source_name: tensor.index_select(0, beam_idx)
        for (source_name, tensor) in state.items()
    }


def _expand_generation_value(value: Any, *, expand_size: int, key: str | None = None) -> Any:
    if key == "cache_position":
        return value

    if value is None:
        return None

    if isinstance(value, torch.Tensor):
        if value.ndim == 0:
            return value

        return value.repeat_interleave(expand_size, dim=0)

    if isinstance(value, AbcMapping):
        return {
            subkey: _expand_generation_value(subvalue, expand_size=expand_size, key=subkey)
            for (subkey, subvalue) in value.items()
        }

    return value


# =============================================================================
# 1. Configuration
# =============================================================================

class MoleculeDecoderConfig(PretrainedConfig):
    """
    HuggingFace config for the conditioned molecule decoder.

    Besides ordinary token-tower dimensions, this config carries
    `latent_side`: the explicit source-to-slots-to-K/V decoder conditioning
    contract.
    """

    model_type = "molecule_llama"
    keys_to_ignore_at_inference = ["past_key_values"]

    # HF diff/JSON serialization must not instantiate this config without the
    # explicit latent-side config fields required by this experiment.
    has_no_defaults_at_init = True

    def __init__(
            self,
            vocab_size: int = 2048,
            hidden_size: int = 512,
            num_hidden_layers: int = 8,
            num_attention_heads: int = 8,
            num_key_value_heads: int = 2,
            intermediate_size: int = 1408,
            multiple_of: int = 256,
            rms_norm_eps: float = 1e-5,
            rope_theta: float = 500000.0,
            dropout: float = 0.1,
            attention_dropout: float = 0.1,
            use_cache: bool = True,
            tie_word_embeddings: bool = True,
            bos_token_id: int = 1,
            eos_token_id: int = 2,
            pad_token_id: int = 0,
            latent_side: dict = None,
            cross_gate_init: float = 0.9,
            **kwargs,
    ):
        self.vocab_size = int(vocab_size)
        self.hidden_size = int(hidden_size)
        self.num_hidden_layers = int(num_hidden_layers)
        self.num_attention_heads = int(num_attention_heads)
        self.num_key_value_heads = int(num_key_value_heads)
        self.intermediate_size = int(intermediate_size)
        self.multiple_of = int(multiple_of)
        self.use_cache = bool(use_cache)

        self.rms_norm_eps = float(rms_norm_eps)
        self.rope_theta = float(rope_theta)
        self.dropout = float(dropout)
        self.attention_dropout = float(attention_dropout)
        self.cross_gate_init = float(cross_gate_init)

        self.latent_side = latent_side

        Require(latent_side is not None) | ValueError

        self._attn_implementation = 'sdpa'

        kwargs['_attn_implementation'] = self._attn_implementation

        Require(self.hidden_size % self.num_attention_heads == 0) | ValueError
        Require(self.num_attention_heads % self.num_key_value_heads == 0) | ValueError

        head_dim = (self.hidden_size // self.num_attention_heads)
        Require(head_dim % 2 == 0) | ValueError

        if multiple_of > 0:
            self.intermediate_size = ((self.intermediate_size + multiple_of - 1) // multiple_of) * multiple_of

        super().__init__(
            bos_token_id=bos_token_id,
            eos_token_id=eos_token_id,
            pad_token_id=pad_token_id,
            tie_word_embeddings=tie_word_embeddings,
            # HF generation branches on these flags. This model is decoder-only;
            # `encoder_hidden_states` carries latent K/V conditioning, not an
            # encoder stack output.
            is_decoder=kwargs.pop("is_decoder", True),
            # TODO: Require the decoder-only flag instead of defaulting an absent value.
            is_encoder_decoder=kwargs.pop("is_encoder_decoder", False),
            **kwargs,
        )


# =============================================================================
# 2. Components
# =============================================================================

def precompute_freqs_cis(
        dim: int,
        end: int,
        theta: float = 500000.0,
        *,
        device: torch.device,
        dtype: torch.dtype,
):
    """
    Build RoPE cos/sin directly on the target compute device and in the
    target attention projection dtype (e.g., bf16/fp16) to avoid hot-loop
    H2D copies and dtype conversions.
    """
    base = torch.arange(0, dim, 2, device=device, dtype=torch.float32)[: (dim // 2)] / dim
    freqs = 1.0 / (theta ** base)  # [D/2], fp32 for accuracy
    ang = torch.outer(torch.arange(end, device=device, dtype=torch.float32), freqs)  # [T, D/2]
    return torch.cos(ang).to(dtype=dtype), torch.sin(ang).to(dtype=dtype)


def repeat_kv(hidden_states: torch.Tensor, n_rep: int) -> torch.Tensor:
    """
    Expand grouped K/V heads to the query-head count.

    Input and output use SDPA layout:
    `[B, n_kv, S, d_h] -> [B, n_kv * n_rep, S, d_h]`.
    """
    batch, num_key_value_heads, slen, head_dim = hidden_states.shape
    if n_rep == 1:
        return hidden_states

    # Expand: (B, n_kv, 1, S, D) -> (B, n_kv, n_rep, S, D)
    hidden_states = hidden_states[:, :, None, :, :].expand(batch, num_key_value_heads, n_rep, slen, head_dim)

    # Reshape: (B, n_kv * n_rep, S, D)
    return hidden_states.reshape(batch, num_key_value_heads * n_rep, slen, head_dim)


def apply_rotary_emb(xq: torch.Tensor, xk: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor):
    """
    Apply RoPE to query/key projections in real-valued even/odd pairs.

    Shapes are token-major before SDPA transposition:
    `xq`: `[B, T, H, d_h]`, `xk`: `[B, T, n_kv, d_h]`.
    `cos` and `sin` may be `[T, d_h/2]` or row-specific
    `[B, T, 1, d_h/2]` after position-id indexing.
    """

    # xq, xk shape: (Batch, Seq, Heads, HeadDim)
    # cos, sin shape: (Seq, HeadDim/2) or (Batch, Seq, 1, HeadDim/2)

    if cos.dim() == 2:
        cos = cos.view(1, xq.shape[1], 1, -1)
        sin = sin.view(1, xq.shape[1], 1, -1)

    # StaticCache slicing: if freqs has more positions than input, slice it.
    if cos.shape[1] > xq.shape[1]:
        cos = cos[:, :xq.shape[1], :, :]
        sin = sin[:, :xq.shape[1], :, :]

    # Keep rotary in the same dtype as the attention projections (bf16/fp16),
    # avoiding float() / complex casts that can break compile/fused paths.
    if cos.dtype != xq.dtype:
        cos = cos.to(dtype=xq.dtype)
        sin = sin.to(dtype=xq.dtype)

    (xq_even, xq_odd) = (xq[..., 0::2], xq[..., 1::2])
    (xk_even, xk_odd) = (xk[..., 0::2], xk[..., 1::2])

    xq_rot_even = (xq_even * cos) - (xq_odd * sin)
    xq_rot_odd = (xq_even * sin) + (xq_odd * cos)

    xk_rot_even = (xk_even * cos) - (xk_odd * sin)
    xk_rot_odd = (xk_even * sin) + (xk_odd * cos)

    xq_out = torch.stack((xq_rot_even, xq_rot_odd), dim=-1).flatten(-2)
    xk_out = torch.stack((xk_rot_even, xk_rot_odd), dim=-1).flatten(-2)

    return xq_out, xk_out


class LlamaAttention(nn.Module):
    """
    One decoder attention site: RoPE self-attention plus latent cross-attention.

    Self-attention uses GQA (`num_key_value_heads <= num_attention_heads`) and
    owns token-cache updates. Cross-attention receives already-expanded latent
    K/V tensors `[B, H, S, d_h]`; latent caching is owned by the outer model.
    """

    def __init__(self, config: MoleculeDecoderConfig, layer_idx: int):
        super().__init__()
        self.layer_idx = layer_idx
        self.n_heads = config.num_attention_heads
        self.n_kv_heads = config.num_key_value_heads
        self.dim = config.hidden_size
        self.head_dim = config.hidden_size // config.num_attention_heads
        self.n_rep = config.num_attention_heads // config.num_key_value_heads
        self.dropout = config.attention_dropout

        self.wqkv = nn.Linear(self.dim, (self.n_heads + 2 * self.n_kv_heads) * self.head_dim, bias=False)
        self.wo = nn.Linear(config.num_attention_heads * self.head_dim, self.dim, bias=False)

        self.cross_q = nn.Linear(self.dim, config.num_attention_heads * self.head_dim, bias=False)
        self.cross_o = nn.Linear(config.num_attention_heads * self.head_dim, self.dim, bias=False)

        self.resid_dropout = nn.Dropout(config.dropout)

    def forward_self(
            self,
            x: torch.Tensor,
            rope_cos: torch.Tensor,
            rope_sin: torch.Tensor,
            mask: Optional[torch.Tensor],
            key_padding_mask: Optional[torch.Tensor] = None,
            past_key_value: Optional[Cache] = None,
            cache_kwargs: Optional[dict] = None,
            is_causal: bool = False,
    ) -> Tuple[torch.Tensor, Optional[Cache]]:
        """Return token self-attention output and the updated token cache."""

        (batch, seq_len, _) = x.shape

        if __debug__:
            if key_padding_mask is not None:
                Require(key_padding_mask.dtype == torch.bool) | TypeError
                Require(key_padding_mask.device == x.device) | ValueError
                Require(key_padding_mask.dim() == 2) | ValueError
                Require(key_padding_mask.shape[0] == batch) | ValueError

        # 1. Self-Attention
        (xq, xk, xv) = self.wqkv(x).split(
            [self.n_heads * self.head_dim, self.n_kv_heads * self.head_dim, self.n_kv_heads * self.head_dim],
            dim=-1,
        )

        xq = xq.view(batch, seq_len, self.n_heads, self.head_dim)
        xk = xk.view(batch, seq_len, self.n_kv_heads, self.head_dim)
        xv = xv.view(batch, seq_len, self.n_kv_heads, self.head_dim)

        xq, xk = apply_rotary_emb(xq, xk, rope_cos, rope_sin)

        # Transpose for SDPA: (B, H, S, D)
        # We ensure contiguous() here to maximize chances of hitting FlashAttention kernel
        xq = xq.transpose(1, 2).contiguous()
        xk = xk.transpose(1, 2).contiguous()
        xv = xv.transpose(1, 2).contiguous()

        # Dynamo fullgraph tracing cannot proxy the local Shape helper
        if __debug__ and not torch.compiler.is_compiling():
            xq << ℝ[batch, self.n_heads, seq_len, self.head_dim]
            xk << ℝ[batch, self.n_kv_heads, seq_len, self.head_dim]

        if past_key_value is not None:
            # Cache.update owns the append/write policy. DynamicCache returns
            # the filled prefix; StaticCache-style caches may return tensors
            # shaped to the fixed cache capacity.
            (xk, xv) = past_key_value.update(xk, xv, self.layer_idx, cache_kwargs)

        trim_to_filled_prefix = (
                (cache_kwargs is not None) and
                ("cache_position" in cache_kwargs) and
                (past_key_value is not None) and
                (not isinstance(past_key_value, StaticCache))
        )

        if trim_to_filled_prefix:
            # Non-static caches attend only over the filled prefix. StaticCache
            # is different: its K/V width is the configured max capacity, and
            # the causal mask is built to that same width. Trimming static K/V
            # would make SDPA see mask width != key/value width.
            cache_position = cache_kwargs["cache_position"]

            if xk.shape[2] > cache_position[-1] + 1:
                xk = xk[:, :, :cache_position[-1] + 1, :]
                xv = xv[:, :, :cache_position[-1] + 1, :]

        # GQA Expansion
        xk = repeat_kv(xk, self.n_rep)
        xv = repeat_kv(xv, self.n_rep)

        attn_mask = mask

        if is_causal:
            # torch SDPA forbids explicit attn_mask when is_causal=True.
            # For right-padding + labels=-100 on pads, causal attention already prevents
            # real tokens from attending to pad keys; pad queries have zero loss gradient.
            if __debug__:
                Require(mask is None) | ValueError
                Require(key_padding_mask is None) | ValueError

            attn_mask = None

        self_out = F.scaled_dot_product_attention(
            xq, xk, xv,
            attn_mask=attn_mask,
            dropout_p=(self.dropout if self.training else 0.0),
            is_causal=is_causal,
        )

        self_out = self_out.transpose(1, 2).contiguous().view(batch, seq_len, -1)
        self_out = self.resid_dropout(self.wo(self_out))

        return self_out, past_key_value

    def forward_cross(
            self,
            x: torch.Tensor,
            cross_k: torch.Tensor,
            cross_v: torch.Tensor,
    ) -> torch.Tensor:
        """Attend token states to this layer's latent K/V memory."""

        (batch, seq_len, _) = x.shape

        if __debug__:
            require_on_device(cross_k, device=x.device, name="cross_k")
            require_on_device(cross_v, device=x.device, name="cross_v")

        cq = (
            self
            .cross_q(x)
            .view(batch, seq_len, self.n_heads, self.head_dim)
            .transpose(1, 2)
            .contiguous()
        )

        if __debug__ and not torch.compiler.is_compiling():
            cq << ℝ[batch, self.n_heads, seq_len, self.head_dim]

        cross_attn_out = F.scaled_dot_product_attention(
            cq, cross_k, cross_v,
            attn_mask=None, dropout_p=(self.dropout if self.training else 0.0), is_causal=False,
        )

        cross_attn_out = cross_attn_out.transpose(1, 2).contiguous().view(batch, seq_len, -1)

        return self.resid_dropout(self.cross_o(cross_attn_out))


class ConditionedLlamaBlock(nn.Module):
    """
    Pre-norm decoder block with cascaded self-attention, cross-attention, FFN.

    Flow:
       x -> Norm -> Self-Attention -> Add
       x -> Norm -> Cross-Attention -> Add
       x -> Norm -> FFN -> Add
    """

    def __init__(self, config: MoleculeDecoderConfig, layer_idx: int):
        super().__init__()
        self.attention = LlamaAttention(config, layer_idx=layer_idx)
        self.feed_forward = SwiGLU(
            config.hidden_size,
            hidden_dim=config.intermediate_size,
            out_dim=config.hidden_size,
            dropout=config.dropout,
            bias=False,
        )

        # We need 3 norms for the sequential "Pre-Norm" topology
        self.attn_norm = RMSNormFp32(config.hidden_size, eps=config.rms_norm_eps)
        self.cross_norm = RMSNormFp32(config.hidden_size, eps=config.rms_norm_eps)
        self.ffn_norm = RMSNormFp32(config.hidden_size, eps=config.rms_norm_eps)

        self.cross_gate = nn.Parameter(torch.tensor([config.cross_gate_init]))

    def forward(
            self,
            x,
            rope_cos,
            rope_sin,
            ck,
            cv,
            mask,
            past_key_value=None,
            cache_kwargs=None,
            is_causal=False,
            key_padding_mask: Optional[torch.Tensor] = None,
    ):
        # 1. Self-Attention (Cascaded)
        h_self = self.attn_norm(x)

        self_out, current_kv = self.attention.forward_self(
            h_self,
            rope_cos, rope_sin,
            mask,
            key_padding_mask=key_padding_mask,
            past_key_value=past_key_value,
            cache_kwargs=cache_kwargs,
            is_causal=is_causal,
        )
        x = x + self_out

        # 2. Cross-Attention (Cascaded)
        h_cross = self.cross_norm(x)
        cross_out = self.attention.forward_cross(h_cross, ck, cv)
        x = x + (self.cross_gate * cross_out)

        # 3. FFN Block (Cascaded)
        h_ffn = self.ffn_norm(x)  # Fixed: Use 'x' (current state), not 'h'
        ffn_out = self.feed_forward(h_ffn)

        y = x + ffn_out  # Fixed: Add to 'x'

        return y, current_kv


# =============================================================================
# 3. Main Model
# =============================================================================

class MoleculeLlamaForCausalLM(PreTrainedModel, GenerationMixin):
    """
    HF-compatible causal LM wrapper for latent-conditioned GRIMACE decoding.

    The model consumes exactly the configured `encoder_hidden_states` sources.
    It returns logits only; training loss is kept outside so sparse-token
    contracts and objective terms stay explicit.
    """

    config_class = MoleculeDecoderConfig
    base_model_prefix = "model"
    _tied_weights_keys = { "lm_head.weight": "model.embed_tokens.weight" }
    _keys_to_ignore_on_load_missing = ["cos_cached", "sin_cached"]

    _supports_sdpa = True

    def __init__(self, config: MoleculeDecoderConfig):
        super().__init__(config)

        self.model = nn.ModuleDict(
            {
                'embed_tokens': nn.Embedding(
                    num_embeddings=config.vocab_size,
                    embedding_dim=config.hidden_size,
                    padding_idx=config.pad_token_id,
                ),
                'layers': nn.ModuleList(
                    [
                        ConditionedLlamaBlock(config, layer_idx=i)
                        for i in range(config.num_hidden_layers)
                    ],
                ),
                'norm': RMSNormFp32(config.hidden_size, eps=config.rms_norm_eps),
            },
        )

        self.lm_head = nn.Linear(config.hidden_size, config.vocab_size, bias=False)

        self.latent_side = latent_side_from_config(config.latent_side)
        self.latent_source_names = frozenset(
            branch.source_name
            for branch in self.latent_side.latent_branch.branches.values()
        )

        # Initialize placeholders; real cache is built on first forward
        self.register_buffer("cos_cached", torch.empty(0, 0), persistent=False)
        self.register_buffer("sin_cached", torch.empty(0, 0), persistent=False)

        self.gradient_checkpointing = False

        self.post_init()

        # PAD is never a legal output token. Zero its input embedding so padded
        # prefix positions are inert when attention runs over rectangular batches.
        with torch.no_grad():
            pad_id = int(self.config.pad_token_id)
            Require(0 <= pad_id < self.config.vocab_size) | ValueError(f"{pad_id=}")
            self.model["embed_tokens"].weight[pad_id].zero_()

        log.debug(f"Initialized {self.__class__.__name__} with {self.latent_source_names = },")

    def _compute_device(self) -> torch.device:
        """Use token embeddings as the authoritative decoder device."""
        return self.model["embed_tokens"].weight.device

    def compile(self, mode: str = "default", fullgraph: bool = False):
        """
        Compiles the forward pass.
        - mode="reduce-overhead": Best for small-batch inference.
        - mode="default" or "max-autotune": Best for high-throughput training.
        """
        if fullgraph:
            # This instance helper has no prewarm boundary. Fullgraph tracing a
            # cold forward would capture lazy RoPE buffer registration/growth,
            # so reject that path explicitly. Steady-state graphability is
            # tested by calling torch.compile(model, fullgraph=True) after an
            # eager prewarm forward.
            raise NotImplementedError("fullgraph compile requires explicit RoPE prewarm")

        self.forward = torch.compile(self.forward, mode=mode, fullgraph=fullgraph)

        return self

    def _ensure_rope(self, needed_len: int, *, device: torch.device, dtype: torch.dtype) -> None:
        """
        Unified RoPE cache manager:
          - Initializes on first use.
          - Migrates to the requested (device, dtype) if mismatched.
          - Grows length geometrically to amortize rebuild cost.

        No data-dependent ops here; shape/numel reads are metadata-only (no sync).
        """

        # Current cached state
        has_cache = self.cos_cached.numel() > 0
        cur_len = self.cos_cached.size(0) if has_cache else 0
        cur_dev = self.cos_cached.device if has_cache else None
        cur_dt = self.cos_cached.dtype if has_cache else None

        # If we already satisfy all constraints, return fast.
        if has_cache and (cur_len >= needed_len) and (cur_dev == device) and (cur_dt == dtype):
            return

        head_dim = self.config.hidden_size // self.config.num_attention_heads
        theta = self.config.rope_theta

        # Decide target length:
        # - If uninitialized → at least 1 (caller may upsize next call).
        # - If shrinking requested → keep current (no downsizing thrash).
        # - If growth requested → double to amortize future resizes.
        if not has_cache:
            target_len = max(1, needed_len)
        elif needed_len <= cur_len:
            target_len = cur_len
        else:
            target_len = max(needed_len, max(1, cur_len) * 2)

        # Rebuild directly on the requested device/dtype to avoid hot-loop casts/copies.
        (cos, sin) = precompute_freqs_cis(
            head_dim,
            target_len,
            theta,
            device=device,
            dtype=dtype,
        )

        # Atomically replace buffers; persistent=False keeps state lean across save/load.
        self.register_buffer('cos_cached', cos, persistent=False)
        self.register_buffer('sin_cached', sin, persistent=False)

    @staticmethod
    def _verify_data_debug(attention_mask, labels):
        """
        Data sanity checks whose CUDA predicates stay asynchronous.

        CPU checks still route through Python so unit tests fail at the exact
        call site. CUDA checks use device assertions to avoid synchronizing the
        training loop on every batch.
        """

        if attention_mask is not None:
            Require(attention_mask.dtype == torch.bool) | TypeError

            ok_right_pad = (attention_mask[:, 1:] <= attention_mask[:, :-1]).all()
            if ok_right_pad.is_cuda:
                torch._assert_async(ok_right_pad)
            else:
                Require(bool(ok_right_pad)) | ValueError("attention_mask must be right-padded (True...True False...False)")

        if labels is not None and attention_mask is not None:
            ok_loss_mask = (labels[~attention_mask.bool()] == -100).all()
            if ok_loss_mask.is_cuda:
                torch._assert_async(ok_loss_mask)
            else:
                Require(bool(ok_loss_mask)) | ValueError("labels must be -100 at pad positions")

    def _latent_kv_from_sources(self, sources):
        """
        Build decoder cross-attention K/V from configured conditioning sources.

        The latent side first emits grouped K/V with n_kv heads.  Decoder
        cross-attention queries use H heads, so this boundary expands grouped
        K/V to query-head geometry once and caches that result during decoding.

        Returns (Ks, Vs):
          Ks, Vs: lists of length L; each tensor [B, H, S, d_h].
        """

        kv_by_layer = self.latent_side(sources)

        n_rep = self.config.num_attention_heads // self.config.num_key_value_heads
        all_ks = [repeat_kv(k, n_rep=n_rep) for (k, _) in kv_by_layer]
        all_vs = [repeat_kv(v, n_rep=n_rep) for (_, v) in kv_by_layer]

        return all_ks, all_vs

    def forward(
            self,
            input_ids: Optional[torch.LongTensor] = None,
            attention_mask: Optional[torch.Tensor] = None,
            position_ids: Optional[torch.LongTensor] = None,
            encoder_hidden_states: Optional[Mapping[str, torch.Tensor]] = None,
            labels: Optional[torch.LongTensor] = None,
            past_key_values: Optional[Union[Cache, List[torch.FloatTensor]]] = None,
            use_cache: Optional[bool] = None,
            output_attentions: Optional[bool] = None,
            output_hidden_states: Optional[bool] = None,
            return_dict: Optional[bool] = None,
            cache_position: Optional[torch.LongTensor] = None,
            inputs_embeds: Optional[torch.FloatTensor] = None,
            **kw,
    ) -> Union[Tuple, CausalLMOutputWithCrossAttentions]:
        del kw

        output_attentions = bool(coalesce(output_attentions, self.config.output_attentions))
        output_hidden_states = bool(coalesce(output_hidden_states, self.config.output_hidden_states))
        use_cache = bool(coalesce(use_cache, self.config.use_cache))
        return_dict = bool(coalesce(return_dict, self.config.use_return_dict))

        # decoder does not support that general HF mode
        assert input_ids is not None
        assert inputs_embeds is None
        assert labels is None
        assert return_dict

        compute_device = self._compute_device()

        if __debug__ and not torch.compiler.is_compiling():
            require_on_device(input_ids, device=compute_device, name="input_ids")
            require_on_device(attention_mask, device=compute_device, name="attention_mask")
            require_on_device(labels, device=compute_device, name="labels")
            require_on_device(position_ids, device=compute_device, name="position_ids")
            require_decoder_conditioning_on_device(
                encoder_hidden_states,
                device=compute_device,
                source_names=self.latent_source_names,
            )

        if __debug__:
            Require(not output_attentions) | NotImplementedError
            Require(encoder_hidden_states is not None) | ValueError
            Require(isinstance(encoder_hidden_states, Mapping)) | TypeError
            Require(set(encoder_hidden_states.keys()) == self.latent_source_names) | ValueError

        latent_conditioning = None

        if use_cache and (not self.training) and (past_key_values is None):
            # Direct prefill must allocate our cache before latent extras are registered
            past_key_values = DynamicCacheWithExtras()

        # 1. Try to retrieve from cache
        if use_cache and isinstance(past_key_values, DynamicCacheWithExtras):
            latent_conditioning = past_key_values.get_extra(LATENT_CONDITIONING_CACHE_KEY)

            if latent_conditioning is not None:
                latent_owner = past_key_values.get_extra(LATENT_OWNER_CACHE_KEY)
                if __debug__:
                    Require(latent_owner is not None) | ValueError("past_key_values cache missing latent owner")

                    for source_name in self.latent_source_names:
                        same_latent = torch.equal(latent_owner[source_name], encoder_hidden_states[source_name])
                        Require(same_latent) | ValueError("encoder latent != past_key_values latent")

        # 2. Compute if missing
        if latent_conditioning is None:
            latent_conditioning = self._latent_kv_from_sources(sources=encoder_hidden_states)

            # 3. Register for future steps
            if use_cache and isinstance(past_key_values, DynamicCacheWithExtras):
                past_key_values.register_extra(
                    name=LATENT_CONDITIONING_CACHE_KEY,
                    value=latent_conditioning,
                    # latent_conditioning is (Ks, Vs), each a per-layer tensor list:
                    reorder_fn=DynamicCacheWithExtras.tuple_of_lists_reorder,
                )
                past_key_values.register_extra(
                    name=LATENT_OWNER_CACHE_KEY,
                    value={
                        source_name: encoder_hidden_states[source_name].detach().clone()
                        for source_name in self.latent_source_names
                    },
                    reorder_fn=_reorder_latent_owner,
                )

        common_kw = dict(
            input_ids=input_ids,
            attention_mask=attention_mask,
            position_ids=position_ids,
            output_hidden_states=output_hidden_states,
            compute_device=compute_device,
            latent_conditioning=latent_conditioning,
        )

        if self.training or (not use_cache):
            return self._forward_train(**common_kw)
        else:
            return self._forward_general(
                **common_kw,
                past_key_values=past_key_values,
                use_cache=use_cache,
                cache_position=cache_position,
            )

    def _forward_train(
            self,
            *,
            input_ids: Optional[torch.LongTensor],
            attention_mask: Optional[torch.Tensor],
            position_ids: Optional[torch.LongTensor],
            output_hidden_states: bool,
            compute_device: torch.device,
            latent_conditioning: Tuple,
    ) -> Union[Tuple, CausalLMOutputWithCrossAttentions]:

        # We enforce "Right-Padding Only" to safely use SDPA(is_causal=True).
        if attention_mask is not None:
            if __debug__:
                self._verify_data_debug(attention_mask, labels=None)

        inputs_embeds = self.model["embed_tokens"](input_ids)
        (batch_size, seq_len, _) = inputs_embeds.shape

        self._ensure_rope(seq_len, device=compute_device, dtype=inputs_embeds.dtype)

        # We still respect position_ids for Right-Padding (so tokens don't drift).
        if position_ids is None:
            position_ids = (
                torch
                .arange(0, seq_len, dtype=torch.long, device=compute_device)
                .unsqueeze(0)
                .expand(batch_size, -1)
                .contiguous()
            )

        cos = self.cos_cached[position_ids].unsqueeze(2)
        sin = self.sin_cached[position_ids].unsqueeze(2)

        h = inputs_embeds
        all_hidden_states = []

        for (ck, cv, layer) in zip(
                *latent_conditioning,
                self.model['layers'],
        ):
            all_hidden_states.append(h)

            if self.gradient_checkpointing and self.training:
                raise NotImplementedError("Gradient checkpointing is not implemented")
            else:
                (h, _) = layer(
                    h,
                    cos, sin, ck, cv,
                    mask=None,  # No explicit mask overhead
                    key_padding_mask=None,  # No padding logic overhead
                    past_key_value=None,
                    cache_kwargs=None,
                    is_causal=True,  # Hit the fast kernel
                )

        h = self.model['norm'](h)
        all_hidden_states.append(h)

        logits = self.lm_head(h)

        return CausalLMOutputWithCrossAttentions(
            loss=None,
            logits=logits,
            past_key_values=None,
            hidden_states=(tuple(all_hidden_states) if output_hidden_states else None),
        )

    def _forward_general(
            self,
            *,
            input_ids: Optional[torch.LongTensor],
            attention_mask: Optional[torch.Tensor],
            position_ids: Optional[torch.LongTensor],
            output_hidden_states: bool,
            compute_device: torch.device,
            latent_conditioning: Tuple,
            #
            past_key_values: Optional[Union[Cache, List[torch.FloatTensor]]] = None,
            use_cache: bool = True,
            cache_position: Optional[torch.LongTensor] = None,
    ) -> Union[Tuple, CausalLMOutputWithCrossAttentions,]:
        # 1. Embeddings
        inputs_embeds = self.model['embed_tokens'](input_ids)
        (batch_size, seq_len, _) = inputs_embeds.shape

        # 2. Cache Bootstrap
        if use_cache and (past_key_values is None):
            past_key_values = DynamicCacheWithExtras()

        # 3. Derive Sequence Positions
        # StaticCache is preallocated, but it still has a filled length. New
        # writes must start at get_seq_length() for both dynamic and static
        # caches; only the returned K/V shape differs later in attention.
        if cache_position is None:
            if isinstance(past_key_values, NoneType):
                start = 0
            elif isinstance(past_key_values, (DynamicCache, StaticCache)):
                start = past_key_values.get_seq_length()
            else:
                raise TypeError(f"Unsupported {type(past_key_values) = }")

            cache_position = torch.arange(start, start + seq_len, device=compute_device)

        if position_ids is None:
            position_ids = cache_position.unsqueeze(0).expand(batch_size, -1)

        # 4. RoPE Preparation
        # Ensure cache is long enough for the current positions.
        (start, seq_len) = (past_key_values.get_seq_length(), input_ids.size(1))
        self._ensure_rope(1 + start + seq_len, device=compute_device, dtype=inputs_embeds.dtype)

        cos = self.cos_cached[position_ids].unsqueeze(2)
        sin = self.sin_cached[position_ids].unsqueeze(2)

        cache_kwargs = { "cache_position": cache_position } if (cache_position is not None) else { }

        # 5. Masking
        # Use create_causal_mask to handle "Chunked Prefill" offsets automatically
        # It detects if we need an explicit 4D mask (Chunked) or can use SDPA internal (Vanilla)
        causal_mask = create_causal_mask(
            config=self.config,
            inputs_embeds=inputs_embeds,
            attention_mask=attention_mask,  # Helper handles casting bool/int automatically
            past_key_values=past_key_values,
            position_ids=position_ids,
        )

        # Logic Update: Determine is_causal_arg
        if causal_mask is not None:
            # If an explicit mask is generated (Chunked prefill, or padding exists),
            # we MUST use it and disable implicit causal logic.
            is_causal_arg = False
        else:
            # Mask is None.
            # If seq_len == 1 (Decoding), we must FORCE is_causal=False.
            # Why? implicit is_causal=True with q_len=1 and k_len>1 fails on
            # PyTorch 'Math' backends (it masks out everything except index 0).
            # If seq_len > 1 (Prefill), we want standard causal masking (True).
            is_causal_arg = (seq_len > 1)

        # 6. Latent per-layer K/V (already repeated to H)
        (Ks, Vs) = latent_conditioning
        assert len(Ks) == len(Vs) == len(self.model['layers'])

        # 7. Layer Loop

        h = inputs_embeds
        all_hidden_states = []

        for (ck, cv, layer) in zip(
                Ks,
                Vs,
                self.model["layers"],
        ):
            all_hidden_states.append(h)

            (h, past_key_values) = layer(
                h,
                cos, sin,
                ck, cv,
                mask=causal_mask,
                past_key_value=past_key_values,
                cache_kwargs=cache_kwargs,
                is_causal=is_causal_arg,
                key_padding_mask=None,  # key padding handled via causal_mask when present
            )

        h = self.model['norm'](h)
        all_hidden_states.append(h)

        logits = self.lm_head(h)

        return CausalLMOutputWithCrossAttentions(
            loss=None,
            logits=logits,
            past_key_values=past_key_values,
            hidden_states=(all_hidden_states if output_hidden_states else None),
        )

    def prepare_inputs_for_generation(
            self,
            input_ids: torch.LongTensor,
            next_sequence_length: int | None = None,
            past_key_values: Cache | None = None,
            attention_mask: torch.LongTensor | None = None,
            inputs_embeds: torch.FloatTensor | None = None,
            is_first_iteration: bool | None = False,
            **kwargs,
    ):
        """
        Decoder-only: standardize inputs for the next generate() step.
        - Mirrors GenerationMixin.prepare_inputs_for_generation's public hook.
        - Preserves additional generation kwargs for forward().
        - Slices input_ids to the active generation suffix.
        - Ensures attention_mask is boolean.
        - Derives cache_position from cache length when absent.
        - Passes the decoder-conditioning latent via encoder_hidden_states (required).
        """

        del is_first_iteration

        Require(inputs_embeds is None) | NotImplementedError

        out = dict(kwargs)
        # TODO: Make ownership of the optional labels key explicit at this boundary.
        out.pop("labels", None)
        # TODO: Make ownership of the optional sequence-length key explicit here.
        out.pop("next_sequence_length", None)

        encoder_hidden_states = out.get("encoder_hidden_states")
        use_cache = coalesce(out.get("use_cache"), True)
        cache_position = out.get("cache_position")
        position_ids = out.get("position_ids")

        # Required/Type checks (explicit; no hasattr)
        Require(encoder_hidden_states is not None) | ValueError("encoder_hidden_states is required")
        Require(use_cache or (past_key_values is None)) | ValueError("use_cache=False but past_key_values is not None")
        Require(isinstance(past_key_values, (Cache, NoneType))) | TypeError(f"{type(past_key_values) = !r}")

        compute_device = self._compute_device()

        if __debug__:
            require_on_device(input_ids, device=compute_device, name="input_ids")
            require_on_device(attention_mask, device=compute_device, name="attention_mask")
            require_on_device(cache_position, device=compute_device, name="cache_position")
            require_on_device(position_ids, device=compute_device, name="position_ids")
            require_decoder_conditioning_on_device(
                encoder_hidden_states,
                device=compute_device,
                source_names=self.latent_source_names,
            )

        # Initialize our custom cache if we are starting a new sequence
        if use_cache:
            if past_key_values is None:
                past_key_values = DynamicCacheWithExtras()
            elif isinstance(past_key_values, DynamicCache) and not isinstance(past_key_values, DynamicCacheWithExtras):
                # We can safely discard the vanilla cache here because at step 0 (prefill)
                # it is empty. If you were doing continuous generation with history,
                # you would need to copy the data over.
                assert not past_key_values.get_seq_length()
                past_key_values = DynamicCacheWithExtras()

        if next_sequence_length is not None:
            input_ids = input_ids[:, -next_sequence_length:]
        elif use_cache:
            if past_key_values is None:
                warm = False
            elif isinstance(past_key_values, (DynamicCache, StaticCache)):
                warm = (past_key_values.get_seq_length() > 0)
            else:
                raise TypeError(f"{type(past_key_values) = !r}")

            if warm:
                input_ids = input_ids[:, -1:]

        input_ids = input_ids.clone(memory_format=torch.contiguous_format)
        sequence_length = input_ids.size(1)

        if position_ids is not None and position_ids.shape[-1] != sequence_length:
            position_ids = position_ids[..., -sequence_length:].clone(memory_format=torch.contiguous_format)

        # Normalize attention mask to bool
        if (attention_mask is not None) and (attention_mask.dtype is not torch.bool):
            once(log.warning)(f"Converting attention_mask from {attention_mask.dtype} to bool")
            attention_mask = attention_mask.ne(0)

        if (position_ids is None) and (attention_mask is not None):
            # cache_position is the absolute write position in the cache.
            # position_ids are per-row RoPE positions, so left-padded batched
            # generation must count only visible tokens in each row.
            position_ids = attention_mask.long().cumsum(-1) - 1
            position_ids.masked_fill_(~attention_mask, 1)
            position_ids = position_ids[..., -sequence_length:].clone(memory_format=torch.contiguous_format)

        # Derive cache positions when absent (explicit; no hasattr)
        if cache_position is None:
            if past_key_values is None:
                start = 0
            elif isinstance(past_key_values, (DynamicCache, StaticCache)):
                start = past_key_values.get_seq_length()
            else:
                raise TypeError(f"unsupported cache type: {type(past_key_values)!r}")

            cache_position = torch.arange(start, start + input_ids.size(1), device=input_ids.device)
        elif cache_position.shape[-1] != sequence_length:
            cache_position = cache_position[-sequence_length:].clone()

        out.update(
            input_ids=input_ids,
            encoder_hidden_states=encoder_hidden_states,
            past_key_values=past_key_values,
            attention_mask=attention_mask,
            use_cache=use_cache,
            cache_position=cache_position,
        )

        if position_ids is not None:
            out["position_ids"] = position_ids

        return out

    @staticmethod
    def _expand_inputs_for_generation(
            expand_size: int = 1,
            is_encoder_decoder: bool = False,
            input_ids: Optional[torch.LongTensor] = None,
            **model_kwargs,
    ) -> tuple[torch.LongTensor, dict[str, Any]]:
        """
        Expand generation inputs from `[B, ...]` to `[B * expand_size, ...]`.

        HF's default implementation only repeats top-level tensors in
        `model_kwargs`. Our decoder conditioning is a mapping of tensors under
        `encoder_hidden_states`, so we must expand that nested structure here
        as well for beam search and multi-return decoding.
        """
        if expand_size == 1:
            return input_ids, model_kwargs

        if input_ids is not None:
            input_ids = input_ids.repeat_interleave(expand_size, dim=0)

        model_kwargs = {
            key: _expand_generation_value(value, expand_size=expand_size, key=key)
            for (key, value) in model_kwargs.items()
        }

        if is_encoder_decoder:
            encoder_outputs = model_kwargs.get("encoder_outputs")
            Require(encoder_outputs is not None) | ValueError("is_encoder_decoder requires encoder_outputs")
            model_kwargs["encoder_outputs"] = _expand_generation_value(encoder_outputs, expand_size=expand_size)

        return input_ids, model_kwargs

    def _reorder_cache(self, past_key_values, beam_idx):
        """Reorder token and latent cache state during beam search."""

        if past_key_values is None:
            return None

        Require(isinstance(past_key_values, DynamicCache)) | TypeError(f"{type(past_key_values) = }")

        if __debug__:
            Require(isinstance(beam_idx, torch.Tensor)) | TypeError(f"{type(beam_idx)= }")
            Require(beam_idx.dtype in (torch.long, torch.int32)) | TypeError(f"{beam_idx.dtype=}")
            Require(beam_idx.ndim == 1) | ValueError(f"{beam_idx.ndim = }")
            Require(beam_idx.device == self._compute_device()) | ValueError(f"{beam_idx.device = }")

        # DynamicCache.reorder_cache() is in-place and returns None.
        # We must return the 'past_key_values' object explicitly.
        past_key_values.reorder_cache(beam_idx)

        return past_key_values
