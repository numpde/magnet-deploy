"""Branch-neutral candidate generation for E02 models.

Callers provide decoder-ready encoder states and the decode policy. This module
owns generation, likelihood ranking, and candidate token decoding; it does not
know whether the states came from NMR, a molecular graph, deployment, or an
evaluation probe.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

import torch

from magnet.stairway.e_02_ch_nmrexp.model.model import SkyTowerModel
from magnet.tokenizers.from_inventory import FromInventoryTokenizer
from magnet.tokenizers.output_token_contract import OutputTokenContract
from magnet.utils.misc import Require


@dataclass(frozen=True, slots=True)
class DecodeConfig:
    """Validated generation policy shared by probes, audits, and inference."""

    max_new_tokens: int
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
        Require(type(self.do_sample) is bool) | TypeError("do_sample must be a bool")
        Require(type(self.use_cache) is bool) | TypeError("use_cache must be a bool")
        Require(self.top_k is None or type(self.top_k) is int) | TypeError("top_k must be an int or None")
        Require(self.top_k is None or self.top_k >= 0) | ValueError("top_k must be non-negative")
        Require(self.top_p is None or type(self.top_p) is float) | TypeError("top_p must be a float or None")
        Require(self.top_p is None or 0.0 < self.top_p <= 1.0) | ValueError("top_p must be in (0, 1]")
        Require(type(self.temperature) is float) | TypeError("temperature must be a float")
        Require(self.temperature > 0.0) | ValueError("temperature must be positive")
        if not self.do_sample:
            Require(self.num_return_sequences <= self.num_beams) | ValueError(
                "deterministic generation needs at least one beam per returned sequence",
            )

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> DecodeConfig:
        """Construct from a resolved config only when its fields are exact."""

        expected = {field.name for field in fields(cls)}
        Require(set(value) == expected) | ValueError(f"decode fields must be exactly {sorted(expected)!r}")
        return cls(**value)


@dataclass(frozen=True, slots=True)
class GeneratedCandidate:
    """One likelihood-ranked generated token sequence."""

    token_ids: tuple[int, ...]
    tokens: tuple[str, ...]

    @property
    def smiles(self) -> str:
        return "".join(self.tokens)


def ranked_generation_candidates(
        *,
        model: SkyTowerModel,
        encoder_hidden_states: dict[str, torch.Tensor],
        tokenizer: FromInventoryTokenizer,
        token_contract: OutputTokenContract,
        decode: DecodeConfig,
        seed: int | None,
) -> tuple[GeneratedCandidate, ...]:
    """Generate and decode candidates ordered by mean next-token log-probability."""

    device = next(model.parameters()).device
    cuda_devices = (
        [device.index if device.index is not None else torch.cuda.current_device()]
        if device.type == "cuda"
        else []
    )
    if seed is None:
        sequences = _ranked_generation_sequences(
            model=model,
            encoder_hidden_states=encoder_hidden_states,
            token_contract=token_contract,
            decode=decode,
        )
    else:
        # Sampling uses process-global generators. Fork and seed only the
        # device used here so explicit reproducibility has no outside effect.
        with torch.random.fork_rng(devices=cuda_devices):
            if device.type == "cuda":
                with torch.cuda.device(device):
                    torch.cuda.manual_seed(seed)
            else:
                torch.random.default_generator.manual_seed(seed)
            sequences = _ranked_generation_sequences(
                model=model,
                encoder_hidden_states=encoder_hidden_states,
                token_contract=token_contract,
                decode=decode,
            )

    candidates = []
    for sequence in sequences:
        sequence = sequence.detach().cpu()
        candidates.append(GeneratedCandidate(
            token_ids=tuple(int(token_id) for token_id in sequence.tolist()),
            tokens=tuple(token_contract.visible_token_texts(tokenizer, sequence)),
        ))
    return tuple(candidates)


def _ranked_generation_sequences(
        *,
        model: SkyTowerModel,
        encoder_hidden_states: dict[str, torch.Tensor],
        token_contract: OutputTokenContract,
        decode: DecodeConfig,
) -> torch.Tensor:
    device = next(model.parameters()).device
    input_ids = torch.tensor(
        [[model.decoder.config.bos_token_id]],
        device=device,
        dtype=torch.long,
    )
    attention_mask = torch.ones_like(input_ids, dtype=torch.bool)

    # `None` means disabled in config. HF's defaults are not this API's decode
    # contract, so null becomes explicit no top-k / no nucleus cutoff.
    top_k = 0 if decode.top_k is None else decode.top_k
    top_p = 1.0 if decode.top_p is None else decode.top_p

    output = model.decoder.generate(
        input_ids=input_ids,
        encoder_hidden_states=encoder_hidden_states,
        attention_mask=attention_mask,
        max_new_tokens=decode.max_new_tokens,
        min_new_tokens=1,
        num_return_sequences=decode.num_return_sequences,
        num_beams=decode.num_beams,
        do_sample=decode.do_sample,
        top_k=top_k,
        top_p=top_p,
        temperature=decode.temperature,
        use_cache=decode.use_cache,
        logits_processor=token_contract.build_logits_processor(),
        pad_token_id=int(model.decoder.config.pad_token_id),
        eos_token_id=int(model.decoder.config.eos_token_id),
        return_dict_in_generate=True,
        output_scores=True,
    )

    transition_scores = model.decoder.compute_transition_scores(
        output.sequences,
        output.scores,
        normalize_logits=True,
        # HF returns beam indices only for beam-style generation outputs.
        beam_indices=getattr(output, "beam_indices", None),
    )
    if __debug__:
        # `-inf` is a valid rank-last score after token masking. NaN is not
        # rankable; assert asynchronously on CUDA to avoid a host sync.
        has_nan = torch.isnan(transition_scores).any()
        if has_nan.is_cuda:
            torch._assert_async(~has_nan)
        else:
            Require(not bool(has_nan)) | FloatingPointError("nan generation transition scores")

    generated = output.sequences[:, input_ids.shape[-1]:]
    lengths = (generated != int(model.decoder.config.pad_token_id)).sum(dim=1).float()
    mean_scores = transition_scores.sum(dim=1) / lengths.clamp_min(1.0)
    return generated[mean_scores.argsort(descending=True)]
