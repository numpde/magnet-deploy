from __future__ import annotations

import contextlib
import functools
import os
import pathlib
from typing import Dict, Any, Callable, List, Optional, Iterable

import torch
import torch.nn.functional as F
from torch import nn, Tensor
from transformers import PreTrainedTokenizerFast, GenerationConfig
from transformers.cache_utils import DynamicCache

from magnet.twig2 import get_logger

log = get_logger("magnet")


class RMSNormFp32(nn.Module):
    """RMSNorm with fp32 statistics/affine multiply and original-dtype output."""

    def __init__(self, hidden_size: int, eps: float = 1e-5):
        super().__init__()
        assert isinstance(hidden_size, int) and (hidden_size >= 1)
        assert isinstance(eps, (float, int)) and (eps > 0)

        self.weight = nn.Parameter(torch.ones(hidden_size))
        self.eps = eps

    def forward(self, x: Tensor) -> Tensor:
        assert x.ndim >= 1
        assert x.shape[-1] == self.weight.numel()

        x_dtype = x.dtype
        x_fp32 = x.float()
        rms = x_fp32.pow(2).mean(dim=-1, keepdim=True).add(self.eps).rsqrt()
        y = x_fp32 * rms
        return (y * self.weight.float()).to(dtype=x_dtype)


class SwiGLU(nn.Module):
    """
    Reusable SwiGLU feed-forward block with a fused gate/value projection.

    If hidden_dim is omitted, uses the common LLaMA-style width:
    hidden_dim = round_up(2/3 * 4 * in_dim, multiple_of).
    """

    def __init__(
            self,
            in_dim: int,
            hidden_dim: Optional[int] = None,
            out_dim: Optional[int] = None,
            *,
            dropout: float = 0.0,
            bias: bool = False,
            multiple_of: Optional[int] = 8,
    ):
        super().__init__()

        if hidden_dim is None:
            hidden_dim = int(2 * (4 * in_dim) / 3)

            if multiple_of is not None:
                hidden_dim = int(multiple_of) * ((hidden_dim + int(multiple_of) - 1) // int(multiple_of))

        if out_dim is None:
            out_dim = in_dim

        self.w_gate_val = nn.Linear(in_dim, 2 * int(hidden_dim), bias=bias)
        self.w_out = nn.Linear(int(hidden_dim), int(out_dim), bias=bias)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x: Tensor) -> Tensor:
        gate, val = self.w_gate_val(x).chunk(2, dim=-1)
        return self.dropout(self.w_out(F.silu(gate) * val))


def rank_zero_only(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        if getattr(self, "global_rank", 0) != 0:
            return
        return fn(self, *args, **kwargs)

    return wrapper


def load_and_verify_state(
        model,
        checkpoint_path,
        weights_only=True,
        prefix_to_strip="model.",
        descend_into: list = [],
):
    """
    Load a checkpoint into the given model with relaxed shape matching and verify the loaded values.

    Args:
        model: torch.nn.Module – the model to load into.
        checkpoint_path: str or Path – path to the checkpoint file.
        weights_only: bool – only tensors, primitive types, dictionaries, and "safe globals".
        prefix_to_strip: str – prefix to remove from keys in the checkpoint (e.g., "model.").
        descend_into: list – list of keys to descend into the state dict before loading.

    Returns:
        None. Logs a summary and warnings for mismatches.
    """

    import torch

    checkpoint_path = pathlib.Path(checkpoint_path).expanduser()
    # log.debug(f"Loading model weights from checkpoint: {checkpoint_path}")

    state_dict = torch.load(checkpoint_path, map_location="cpu", weights_only=weights_only)
    state_dict = state_dict.get("state_dict", state_dict)

    # Optionally remove prefix
    clean_state_dict = {
        k[len(prefix_to_strip):] if k.startswith(prefix_to_strip) else k: v
        for k, v in state_dict.items()
    }

    for k in descend_into:
        try:
            clean_state_dict = clean_state_dict[k]
        except:
            pass

    # Load with relaxed rules
    (missing_keys, unexpected_keys) = model.load_state_dict(clean_state_dict, strict=False)

    if missing_keys:
        log.warning(f"Missing keys not loaded into model: {missing_keys}")

    if unexpected_keys:
        log.warning(f"Unexpected keys in checkpoint: {unexpected_keys}")

    # Verification pass: value checks
    model_state = model.state_dict()
    (total, matched, shape_mismatched) = (0, 0, 0)

    for (k, loaded_tensor) in clean_state_dict.items():
        if k not in model_state:
            continue

        total += 1
        current_tensor = model_state[k]
        if current_tensor.shape != loaded_tensor.shape:
            shape_mismatched += 1
            log.warning(f"Shape mismatch for '{k}': model {current_tensor.shape}, checkpoint {loaded_tensor.shape}")
        elif torch.equal(current_tensor, loaded_tensor):
            matched += 1
        else:
            log.warning(f"Value mismatch for '{k}' (shapes match)")

    log.debug(f"Loaded {total} keys: {matched} matched exactly, {shape_mismatched} had shape mismatches.")


@contextlib.contextmanager
def _gradgrad_safe_sdpa_ctx(*, enable: bool, device=None):
    """
    Force a double-backward-safe SDPA backend (MATH) whenever higher-order
    grads are needed (e.g., Sophia-H with create_graph=True).
    """
    if not enable:
        yield
        return

    from torch.nn.attention import sdpa_kernel, SDPBackend

    with sdpa_kernel([SDPBackend.MATH]):
        yield


CacheReorderFn = Callable[[Any, torch.LongTensor], Any]


class DynamicCacheWithExtras(DynamicCache):
    """
    A generic KV cache that allows registering arbitrary auxiliary states
    (like latent codes, memory banks, or sidecar states) that must persist
    and be reordered during beam search.
    """

    def __init__(self) -> None:
        super().__init__()
        self.extras: Dict[str, Any] = { }
        self._reorder_funcs: Dict[str, CacheReorderFn] = { }

    def register_extra(self, name: str, value: Any, reorder_fn: CacheReorderFn) -> None:
        """
        Register a new persistent state.

        Args:
            name: Unique identifier for the state.
            value: The state object (Tensor, List, Tuple, etc.).
            reorder_fn: A static method from this class (or custom function)
                        that handles (state, indices) -> reordered_state.
        """
        self.extras[name] = value
        self._reorder_funcs[name] = reorder_fn

    def get_extra(self, name: str, default: Any = None) -> Any:
        return self.extras.get(name, default)

    def reorder_cache(self, beam_idx: torch.LongTensor) -> None:
        """
        Reorders the standard KV cache AND all registered extras.
        """
        # 1. Reorder standard self-attention cache (parent logic)
        super().reorder_cache(beam_idx)

        # 2. Reorder all registered extra states
        for name, value in self.extras.items():
            if name in self._reorder_funcs:
                reorder_fn = self._reorder_funcs[name]
                self.extras[name] = reorder_fn(value, beam_idx)

    # =========================================================================
    # Static Reordering Strategies
    # =========================================================================

    @staticmethod
    def standard_tensor_reorder(state: torch.Tensor, beam_idx: torch.LongTensor) -> torch.Tensor:
        """Standard reordering for a single tensor with batch dim 0."""
        return state.index_select(0, beam_idx)

    @staticmethod
    def list_of_tensors_reorder(state: List[torch.Tensor], beam_idx: torch.LongTensor) -> List[torch.Tensor]:
        """Standard reordering for a list of tensors (e.g., per-layer states)."""
        return [t.index_select(0, beam_idx) for t in state]

    @staticmethod
    def tuple_of_lists_reorder(state: Any, beam_idx: torch.LongTensor) -> Any:
        """
        Specific reordering for (Ks, Vs) tuples used in cross-attention.
        Expected shape: (List[Tensor], List[Tensor])
        """
        (Ks, Vs) = state
        return (
            [k.index_select(0, beam_idx) for k in Ks],
            [v.index_select(0, beam_idx) for v in Vs],
        )


def generation_scores_from_outputs(
        model: Any,
        outputs: Any,
        *,
        token_scores: tuple[Tensor, ...],
        input_len: int,
        eos_token_id: Optional[int] = None,
        pad_token_id: Optional[int] = None,
        normalize_logits: bool = True,
        include_eos: bool = True,
) -> Dict[str, torch.Tensor]:
    """
        Computes sequence-level log-probabilities from `model.generate` outputs.

        Vectorizes the alignment of generation scores with tokens, handling beam search
        indices and variable-length sequences (via EOS/PAD masking) on the GPU.

        Args:
            model: Model used for generation (must implement `compute_transition_scores`).
            outputs: Output from `model.generate`, supplying sequences and beam
                ancestry when present (use `return_dict_in_generate=True`).
            token_scores: Per-step logits or processed scores to normalize and
                reduce. The caller owns this choice and any vocabulary masking.
            input_len (int): Length of the input prompt (e.g., `input_ids.shape[1]`).
                Used to slice generated tokens from the full sequence.
            eos_token_id (int, optional): EOS token ID. If provided, scores after the
                first occurrence are masked out.
            pad_token_id (int, optional): Padding token ID. If provided and distinct
                from EOS, tokens matching this ID are masked out.
            normalize_logits (bool, default=True): Whether to normalize logits into
                log-probabilities via log_softmax.
            include_eos (bool, default=True): Whether to include the EOS token itself
                in the score summation and length count.

        Returns:
            Dict[str, torch.Tensor]:
                - 'sequence_logp'      : (R,) Sum of log-probs for each sequence.
                - 'sequence_mean_logp' : (R,) Average log-prob per token.
                - 'sequence_len'       : (R,) Valid token count (Int64).
                - 'token_logp'         : (R, T) Per-step log-probs aligned with tokens.
                - 'mask'               : (R, T) Validity mask (True=counted).
                - 'gen_tokens'         : (R, T) Generated token IDs (excluding prompt).
    """

    if not hasattr(outputs, 'sequences'):
        raise TypeError("outputs must have .sequences (use return_dict_in_generate=True).")

    if len(token_scores) == 0:
        raise ValueError("generation_scores_from_outputs: token_scores is empty")

    cfg = getattr(model, "config", None)

    if eos_token_id is None:
        eos_token_id = getattr(cfg, "eos_token_id", None)

    if pad_token_id is None:
        pad_token_id = getattr(cfg, "pad_token_id", None)

    input_len = int(input_len)

    if eos_token_id is not None:
        eos_token_id = int(eos_token_id)

    if pad_token_id is not None:
        pad_token_id = int(pad_token_id)

    # 1. Compute raw transition scores
    # This aligns the scores with the generated sequence using beam indices if present.
    token_logp = model.compute_transition_scores(
        outputs.sequences,
        token_scores,
        beam_indices=getattr(outputs, 'beam_indices', None),
        normalize_logits=normalize_logits,
    )  # (R, T)

    (R, T) = token_logp.shape

    end = input_len + T

    if end > outputs.sequences.shape[1]:
        raise ValueError(
            f"slice out of bounds: input_len={input_len}, T={T}, sequences.shape[1]={outputs.sequences.shape[1]}",
        )

    # 2. Slice generated tokens using explicit input_len
    # We slice exactly T tokens starting from input_len to ensure alignment.
    gen_tokens = outputs.sequences[:, input_len: end]

    # Sanity check: ensure we actually got the shape we expected
    if gen_tokens.shape[1] != T:
        raise ValueError(
            f"Shape mismatch: computed {T} score steps, but sequences has {gen_tokens.shape[1]} tokens after input_len.",
        )

    # 3. Vectorized Masking
    mask = torch.ones((R, T), dtype=torch.bool, device=gen_tokens.device)

    # A. Handle EOS Truncation
    if eos_token_id is not None:
        is_eos = gen_tokens == eos_token_id

        # Find the index of the first EOS. argmax returns 0 if not found, so we check .any()
        has_eos = is_eos.any(dim=1)
        first_eos_idx = is_eos.int().argmax(dim=1)  # (R,)

        # Create a range grid [0, 1, ..., T-1] -> (1, T)
        indices = torch.arange(T, device=gen_tokens.device).unsqueeze(0)

        # Calculate the "stop index" for each row
        # If eos exists: stop at eos_idx (include) or eos_idx (exclude)
        # If no eos: stop at T (include all)

        # Default stop is T (end of sequence)
        stop_indices = torch.full((R,), T, device=gen_tokens.device, dtype=torch.long)

        # If we have EOS, update the stop index
        if include_eos:
            # We want to keep the EOS token, so we keep indices <= first_eos_idx
            # But since range is 0-indexed, if EOS is at 5, we want to keep 0,1,2,3,4,5.
            # So the condition is index <= first_eos_idx
            stop_indices = torch.where(has_eos, first_eos_idx, stop_indices)
            eos_mask = indices <= stop_indices.unsqueeze(1)
        else:
            # We exclude EOS, so we keep indices < first_eos_idx
            stop_indices = torch.where(has_eos, first_eos_idx, stop_indices)
            eos_mask = indices < stop_indices.unsqueeze(1)

        mask = mask & eos_mask

    # B. Handle Padding (independent of EOS logic, e.g. if model runs out of length and outputs PAD)
    if pad_token_id is not None:
        # If pad is same as EOS, the EOS logic above handles it. Only filter if distinct.
        if pad_token_id != eos_token_id:
            mask = mask & (gen_tokens != pad_token_id)

    # 4. Aggregation
    # Excluded transitions can be -inf; multiplying them by zero yields NaN.
    sequence_logp = token_logp.masked_fill(~mask, 0).sum(dim=1)

    # Cast sequence_len to explicit integer for downstream sanity
    sequence_len = mask.sum(dim=1).to(torch.long)

    # Use float version for division, clamp to avoid div/0
    sequence_mean_logp = sequence_logp / sequence_len.clamp_min(1).to(token_logp.dtype)

    return {
        'sequence_logp': sequence_logp,  # (R,)
        'sequence_mean_logp': sequence_mean_logp,  # (R,)
        'sequence_len': sequence_len,  # (R,) Int64
        'token_logp': token_logp,  # (R, T)
        'mask': mask,  # (R, T) Bool
        'gen_tokens': gen_tokens,  # (R, T)
    }


def optimizer_effective_stats(
        optimizer: torch.optim.Optimizer,
        *,
        prefix: str,
) -> Dict[str, float]:
    """
    Return the optimizer's *effective* (live) hyperparameters, taken from
    `optimizer.param_groups` at call time.

    This logs what the optimizer is actually using right now (e.g., after any
    scheduler updates), not what was originally specified in config.

    Notes:
      - Reads only Python scalars from param groups (CPU-side).
      - Intentionally does not inspect `pg["params"]` or optimizer `state`.
    """
    out: Dict[str, float] = { }

    for (gi, pg) in enumerate(optimizer.param_groups):
        base = f"{prefix}opt/g{gi}/"

        out[base + "lr"] = float(pg["lr"])

        if "weight_decay" in pg:
            out[base + "weight_decay"] = float(pg["weight_decay"])

    return out


def format_nonfinite_gradient_report(model: nn.Module) -> str:
    """
    Return one line per parameter whose gradient contains NaN or Inf.

    This is an exception-boundary diagnostic: it intentionally synchronizes
    accelerator tensors so the training error names the parameter that first
    made gradient clipping impossible.
    """

    lines = []

    for (name, parameter) in model.named_parameters():
        if (grad := parameter.grad) is None:
            continue

        grad_values = grad.coalesce().values() if grad.is_sparse else grad
        finite = torch.isfinite(grad_values)
        if bool(finite.all().item()):
            continue

        shape = tuple(grad.shape)
        nan_count = int(torch.isnan(grad_values).sum().item())
        posinf_count = int(torch.isposinf(grad_values).sum().item())
        neginf_count = int(torch.isneginf(grad_values).sum().item())

        lines.append(f"{name = }, {shape = }, {nan_count = }, {posinf_count = }, {neginf_count = },")

    return "\n".join(lines)


def detach_param_grads_inplace(params: Iterable[nn.Parameter]) -> int:
    """
    Convert each parameter's .grad into a detached leaf tensor (same value),
    breaking any reference cycles from backward(create_graph=True).

    Call AFTER:
      - loss.backward(...) (and scaler.unscale_(optimizer) if AMP)
    Call BEFORE:
      - gradient clipping / optimizer.step()

    Notes
    - Safe with AMP and standard optimizers.
    - For gradient accumulation, call only on the micro-batch where you step.
    - Not for meta-learning (do not use if you need to differentiate through the update).

    Returns
    -------
    int
        Number of parameters whose grads were converted.
    """

    n = 0

    for p in params:
        g: Tensor | None = p.grad

        if g is None:
            continue

        # Hard break: drop the old graph reference, then reattach a plain tensor
        plain = g.detach()
        p.grad = None
        p.grad = plain

        n += 1

    return n


def install_parent_cuda_guard(_callback=None, _orig_lazy_init=getattr(torch.cuda, "_lazy_init", None)) -> None:
    if not callable(_orig_lazy_init):
        return

    def _lazy_init_guard(*args, **kwargs):
        if callable(_callback):
            try:
                _callback(os.getpid())
            except Exception:
                pass
        return _orig_lazy_init(*args, **kwargs)

    torch.cuda._lazy_init = _lazy_init_guard


def detach_all(metrics: dict):
    """Detach all tensors in a nested dict structure."""

    out = { }

    for (k, v) in metrics.items():
        if isinstance(v, torch.Tensor):
            out[k] = v.detach()
        elif isinstance(v, dict):
            out[k] = detach_all(v)
        else:
            out[k] = v

    return out


def count_parameters(module, *, trainable_only: bool) -> int:
    return int(sum(p.numel() for p in module.parameters() if (trainable_only <= p.requires_grad)))


def build_generation_config(
        tokenizer: PreTrainedTokenizerFast,
        **kwargs: object,
) -> GenerationConfig:
    """
    HF-native generation policy for molecule decoding.

    `suppress_tokens` is the generation-time contract: decoder/control tokens
    are legal vocabulary rows, but not legal molecule outputs. EOS is excluded
    from suppression because generation must be able to terminate normally.
    """

    suppressed_ids = sorted(
        token_id
        for token_id in tokenizer.all_special_ids
        if token_id != tokenizer.eos_token_id
    )

    return GenerationConfig(
        bos_token_id=tokenizer.bos_token_id,
        eos_token_id=tokenizer.eos_token_id,
        pad_token_id=tokenizer.pad_token_id,
        suppress_tokens=suppressed_ids,
        renormalize_logits=True,
        **kwargs,
    )
