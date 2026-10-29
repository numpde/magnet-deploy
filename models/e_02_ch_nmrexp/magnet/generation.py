"""Generate conditioned token sequences and rank by fixed-vocabulary model likelihood."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass, fields
from functools import partial
from typing import Any

import torch
from transformers import PreTrainedModel

from magnet.tokenizers.from_inventory import FromInventoryTokenizer
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.misc import Require
from magnet.utils.torch import generation_scores_from_outputs


class ModelOperationFailed(RuntimeError):
    """A named model invocation raised; its original exception is the cause.

    This fact alone does not authorize retry or identify a device failure.
    """


@dataclass(frozen=True, slots=True)
class DecodeConfig:
    """Explicit generation settings; callers own defaults and saved-config migration."""

    max_new_tokens: int
    min_new_tokens: int
    num_return_sequences: int
    num_beams: int
    do_sample: bool
    top_k: int | None
    top_p: float | None
    temperature: float
    use_cache: bool

    def __post_init__(self) -> None:
        for name in ("max_new_tokens", "num_return_sequences", "num_beams"):
            value = getattr(self, name)
            Require(type(value) is int) | TypeError(f"{name} must be an int")
            Require(value >= 1) | ValueError(f"{name} must be positive")
        Require(type(self.min_new_tokens) is int) | TypeError("min_new_tokens must be an int")
        Require(0 <= self.min_new_tokens <= self.max_new_tokens) | ValueError(
            f"DecodeConfig: expected 0 ≤ min_new_tokens ≤ max_new_tokens, {self.min_new_tokens=}, {self.max_new_tokens=}",
        )
        Require(type(self.do_sample) is bool) | TypeError(
            f"DecodeConfig: expected bool, {self.do_sample=}, type={type(self.do_sample).__name__}",
        )
        Require(type(self.use_cache) is bool) | TypeError("use_cache must be a bool")
        Require((self.top_k is None) or (type(self.top_k) is int)) | TypeError("top_k must be an int or None")
        Require((self.top_k is None) or (self.top_k >= 0)) | ValueError("top_k must be non-negative")
        Require((self.top_p is None) or (type(self.top_p) is float)) | TypeError(
            f"DecodeConfig: expected float or None, {self.top_p=}, type={type(self.top_p).__name__}",
        )
        Require((self.top_p is None) or (0.0 < self.top_p <= 1.0)) | ValueError("top_p must be in (0, 1]")
        Require(type(self.temperature) is float) | TypeError("temperature must be a float")
        Require(self.temperature > 0.0) | ValueError(f"DecodeConfig: expected > 0, {self.temperature=}")
        if not self.do_sample:
            Require(self.num_return_sequences <= self.num_beams) | ValueError(
                f"DecodeConfig: deterministic generation needs num_return_sequences ≤ num_beams, "
                f"{self.num_return_sequences=}, {self.num_beams=}",
            )

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> DecodeConfig:
        """Accept only the exact resolved schema, without coercing saved values."""

        expected = {field.name for field in fields(cls)}
        Require(set(value) == expected) | ValueError(f"decode fields must be exactly {sorted(expected)!r}")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class GeneratedCandidate:
    """A rectangular generated row and its EOS-inclusive model log-probability."""

    token_ids: tuple[int, ...]
    tokens: tuple[str, ...]
    log_probability: float
    token_count: int
    terminated: bool

    @property
    def text(self) -> str:
        return "".join(self.tokens)

    @property
    def mean_log_probability(self) -> float:
        return self.log_probability / self.token_count


@torch.inference_mode()
def generate_candidates(
        *,
        decoder: PreTrainedModel,
        encoder_hidden_states: dict[str, torch.Tensor],
        tokenizer: FromInventoryTokenizer,
        token_contract: OutputTokenContract,
        decode: DecodeConfig,
        seed: int | None,
) -> tuple[tuple[GeneratedCandidate, ...], ...]:
    """Return B groups of K candidates, stably ranked by mean model log-probability.

    Conditioning tensors have shape [B, ...]; native generation expands them.
    Scores use the static allowed vocabulary, excluding sampling/search edits.
    A seed scopes decoder randomness only; callers own stochastic encoding.
    Seeded calls must not overlap other process-global Torch RNG users.
    If decoder.generate raises, ModelOperationFailed chains that exception.
    """

    assert encoder_hidden_states
    batch_size = next(iter(encoder_hidden_states.values())).shape[0]
    assert batch_size > 0
    assert all(source.shape[0] == batch_size for source in encoder_hidden_states.values())
    Require((seed is None) or (type(seed) is int)) | TypeError(f"generate_candidates: {seed=}")
    device = next(decoder.parameters()).device
    input_ids = torch.full(
        (batch_size, 1), token_contract.special.bos_token_id,
        device=device, dtype=torch.long,
    )

    with ExitStack() as scope:
        if seed is not None:
            assert device.type in {"cpu", "cuda"}
            cuda_devices = [device.index] if device.type == "cuda" else []
            scope.enter_context(torch.random.fork_rng(devices=cuda_devices))
            torch.random.default_generator.manual_seed(seed)
            if device.type == "cuda":
                with torch.cuda.device(device):
                    torch.cuda.manual_seed(seed)

        attention_mask = torch.ones_like(input_ids, dtype=torch.bool)
        logits_processor = token_contract.build_logits_processor()
        operation = partial(decoder.generate,
            input_ids=input_ids,
            attention_mask=attention_mask,
            encoder_hidden_states=encoder_hidden_states,
            max_new_tokens=decode.max_new_tokens,
            min_new_tokens=decode.min_new_tokens,
            num_return_sequences=decode.num_return_sequences,
            num_beams=decode.num_beams,
            do_sample=decode.do_sample,
            top_k=0 if decode.top_k is None else decode.top_k,
            top_p=1.0 if decode.top_p is None else decode.top_p,
            temperature=decode.temperature,
            use_cache=decode.use_cache,
            logits_processor=logits_processor,
            pad_token_id=token_contract.special.pad_token_id,
            eos_token_id=token_contract.special.eos_token_id,
            return_dict_in_generate=True,
            output_scores=True,
            output_logits=True,
        )
        try:
            output = operation()
        except Exception as error:
            raise ModelOperationFailed("decoder.generate did not return usable output") from error

    assert output.sequences.shape[0] == batch_size * decode.num_return_sequences
    raw_logits = tuple(
        token_contract.mask_illegal_logits_(step.float().clone())
        for step in output.logits
    )
    scores = generation_scores_from_outputs(
        decoder, output, token_scores=raw_logits, input_len=1,
        eos_token_id=token_contract.special.eos_token_id,
        pad_token_id=token_contract.special.pad_token_id,
    )
    Require(bool(torch.isfinite(scores["sequence_logp"]).all())) | FloatingPointError(
        "generate_candidates: nonfinite model log-probability for a generated candidate",
    )

    candidates = []
    for sequence, log_probability, token_count in zip(
        output.sequences[:, 1:].detach().cpu(),
        scores["sequence_logp"].tolist(), scores["sequence_len"].tolist(),
        strict=True,
    ):
        token_ids = tuple(sequence.tolist())
        eos = token_contract.special.eos_token_id
        terminated = eos in token_ids
        prefix_length = token_ids.index(eos) + 1 if terminated else len(token_ids)
        assert token_count > 0
        assert token_count == prefix_length  # PAD is only valid after EOS.
        candidates.append(GeneratedCandidate(
            token_ids=token_ids,
            tokens=tuple(token_contract.visible_token_texts(tokenizer, sequence)),
            log_probability=log_probability,
            token_count=token_count,
            terminated=terminated,
        ))

    count = decode.num_return_sequences
    return tuple(
        tuple(sorted(
            candidates[start:start + count],
            key=lambda candidate: candidate.mean_log_probability, reverse=True,
        ))
        for start in range(0, len(candidates), count)
    )
