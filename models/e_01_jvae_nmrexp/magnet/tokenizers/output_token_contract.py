"""
Decoder-output legality for tokenizer ids.

The tokenizer has more special ids than the decoder is allowed to emit as
molecule content. BOS/PAD/SEP/CLS/MASK are structural; they may appear in
inputs or rectangular batches, but they must not be supervised targets or
sampled output tokens. EOS is different: it is a real output token because it
terminates the molecule. UNK is also kept legal because GRIMACE supervision can
use it as an explicit unknown-fragment placeholder.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypeVar

import torch
from transformers.generation.logits_process import LogitsProcessor, LogitsProcessorList

from magnet.tokenizers.special_token_ids import SpecialTokenIds
from magnet.utils.misc import Require

# `mask_illegal_logits_` mutates and returns the exact logits object it receives.
# Keep that identity in the type contract: HF passes `FloatTensor` scores, while
# training code usually sees device/dtype-generic `Tensor` logits.
LogitsT = TypeVar("LogitsT", bound=torch.Tensor)


class _SuppressIllegalTokens(LogitsProcessor):
    """
    HF `generate(...)` adapter for the same masking used by training losses.
    """

    def __init__(self, contract: "OutputTokenContract"):
        self.contract = contract

    def __call__(self, input_ids: torch.LongTensor, scores: torch.FloatTensor) -> torch.FloatTensor:
        del input_ids
        return self.contract.mask_illegal_logits_(scores)


@dataclass(frozen=True)
class OutputTokenContract:
    """
    One tokenizer-id law shared by loss, generation, and display.

    Build this once from configured tokenizer ids. Loss code uses it to reject
    impossible supervision, generation uses it to suppress structural specials,
    and display code uses it to cut/strip generated rectangular sequences.
    """

    vocab_size: int
    special: SpecialTokenIds

    def __post_init__(self) -> None:
        Require(self.vocab_size > 0) | AssertionError(f"Expected positive vocab_size, got {self.vocab_size}")

        by_name = self.id_name_map()

        for (name, token_id) in by_name.items():
            Require(isinstance(token_id, int)) | TypeError(f"{name} must be int, got {type(token_id)!r}")
            Require(0 <= token_id < self.vocab_size) | AssertionError(f"{name} {token_id=} {self.vocab_size=}")

        # Forbid/strip decisions are id-based, so every special must have one unambiguous role
        Require(len(set(by_name.values())) == len(by_name)) | AssertionError(f"not unique: {by_name=}")

        # EOS is a supervised molecular-output token: it ends the sequence but
        # is not forbidden content like BOS/PAD/SEP/CLS/MASK.
        Require(self.special.eos_token_id not in self.special.forbidden_token_ids) | AssertionError(
            f"EOS must stay legal: {by_name=}",
        )

    @classmethod
    def of(cls, vocab_size: int, **special) -> "OutputTokenContract":
        """
        Build from a config object that declares `vocab_size` and special ids.
        """

        return cls(vocab_size=int(vocab_size), special=SpecialTokenIds.of(**special))

    def id_name_map(self) -> dict[str, int]:
        """
        Return special-token ids with stable names for diagnostics.
        """

        return self.special.by_name()

    def _forbidden_tensor(self, device: torch.device) -> torch.Tensor:
        return torch.tensor(self.special.forbidden_token_ids, device=device, dtype=torch.long)

    def _decode_strip_tensor(self, device: torch.device) -> torch.Tensor:
        return torch.tensor(self.special.stripped_decode_token_ids, device=device, dtype=torch.long)

    def mask_illegal_logits_(self, logits: LogitsT) -> LogitsT:
        """
        Set structural-special columns to `-inf` in-place.

        Call this after the decoder forward and before sparse KL, sampling, or
        beam search. EOS and UNK are deliberately left finite.
        """

        if __debug__:
            Require(logits.shape[-1] == self.vocab_size) | AssertionError(f"{logits.shape=} vs {self.vocab_size=}")

        logits.index_fill_(dim=-1, index=self._forbidden_tensor(logits.device), value=float("-inf"))
        return logits

    def assert_sparse_targets_legal(self, tok_idx: torch.Tensor, *, where: str) -> None:
        """
        Validate sparse molecule-output target ids before a loss indexes logits.

        Pass the real target vocabulary ids, for example
        `batch["alt_smiles_sup"]["tok_idx"]`. Dense label masks such as `-100`
        are not molecule tokens; filter them before calling this.
        """

        tok_idx = tok_idx.to(dtype=torch.long)
        forbidden = self._forbidden_tensor(tok_idx.device)
        bad_mask = (tok_idx < 0) | (tok_idx >= self.vocab_size) | torch.isin(tok_idx, forbidden)

        if not bool(bad_mask.any().item()):
            return

        bad_ids = sorted({ int(x) for x in tok_idx[bad_mask].detach().cpu().tolist() })
        names_by_id = { token_id: name for (name, token_id) in self.id_name_map().items() }
        bad_names = [names_by_id.get(token_id, f"id={token_id}") for token_id in bad_ids]

        raise ValueError(f"Illegal supervised output tokens at {where}: ids={bad_ids} names={bad_names}")

    def decode_visible_tokens(self, tokenizer: Any, token_ids: torch.Tensor) -> str:
        """
        Decode one generated sequence as visible molecule text.

        Generation returns rectangular tensors: tokens after the first EOS are
        padding tail, not molecule text. Before converting ids, this method
        cuts at EOS and removes display-only structural specials while keeping
        visible content such as UNK.
        """

        return "".join(self.visible_token_texts(tokenizer, token_ids))

    def visible_token_texts(self, tokenizer: Any, token_ids: torch.Tensor) -> list[str]:
        """
        Return visible token strings for a generated molecule sequence.

        Do not call HF `decode(...)` here: WordLevel tokenizers insert display
        spaces between tokens, but GRIMACE/SMILES text is formed by direct token
        concatenation. RDKit treats those spaces as syntax, so scoring must use
        the exact external token strings.
        """

        token_ids = token_ids.to(dtype=torch.long)

        # Generation can continue after EOS because tensors are rectangular;
        # those tail tokens are not part of the molecule.
        eos_positions = torch.nonzero(token_ids == self.special.eos_token_id, as_tuple=False).flatten()

        if eos_positions.numel():
            token_ids = token_ids[:int(eos_positions[0].item())]

        keep_mask = ~torch.isin(token_ids, self._decode_strip_tensor(token_ids.device))
        visible_ids = token_ids[keep_mask].detach().cpu().tolist()

        return [
            str(tokenizer.convert_ids_to_tokens(int(token_id)))
            for token_id in visible_ids
        ]

    def build_logits_processor(self) -> LogitsProcessorList:
        """
        Build the HF generation hook for this token law.
        """

        return LogitsProcessorList([_SuppressIllegalTokens(self)])
