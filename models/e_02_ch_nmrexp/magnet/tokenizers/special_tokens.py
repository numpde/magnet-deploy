"""
Construction-time special-token policy for fixed vocabularies.

The reserved prefix is part of the vocabulary layout: active HF control tokens
come first, `[RES_*]` placeholders fill the remaining reserved slots, and normal
inventory tokens start after that. Keeping this as a value object makes tokenizer
rebuilds deterministic and inspectable.
"""

from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass(frozen=True, slots=True)
class SpecialTokens:
    """
    Special-token strings and reserved prefix size.

    Field order is vocabulary order for active HF specials. Increasing
    `special_slots_total` reserves more ids before ordinary inventory tokens;
    decreasing it below the active-special count is invalid.
    """

    unk_token: str = "[UNK]"  # OOV inventory/debug token; fixed at id 0.
    bos_token: str = "[BOS]"  # Causal decoder trigger token.
    eos_token: str = "[EOS]"  # Generation/loss sequence terminator.
    sep_token: str = "[SEP]"  # HF sequence separator; skipped during decode.
    pad_token: str = "[PAD]"  # Batch fill token; embedding row is kept inert.
    cls_token: str = "[CLS]"  # HF classification marker; skipped during decode.
    mask_token: str = "[MASK]"  # Corruption/prefix-supervision placeholder.

    special_slots_total: int = 32

    @property
    def active_token_kwargs(self) -> dict[str, str]:
        """
        HF constructor kwargs for active special-token strings.
        """

        # Dataclass field order is the vocabulary order for active specials.
        return {
            token_field.name: str(getattr(self, token_field.name))
            for token_field in fields(self)
            if token_field.name.endswith("_token")
        }

    @property
    def reserved_tokens(self) -> tuple[str, ...]:
        """
        Placeholder specials occupying reserved prefix slots.
        """

        active_count = len(self.active_token_kwargs)
        assert self.special_slots_total >= active_count

        return tuple(
            f"[RES_{i:02d}]"
            for i in range(active_count, self.special_slots_total)
        )

    @property
    def vocabulary_prefix(self) -> tuple[str, ...]:
        """
        The complete special/reserved prefix before inventory tokens.
        """

        return *self.active_token_kwargs.values(), *self.reserved_tokens

    def vocabulary(self, tokens: tuple[str, ...]) -> tuple[str, ...]:
        """
        Full vocabulary in id order.
        """

        vocabulary = (*self.vocabulary_prefix, *tokens)
        assert len(vocabulary) == len(set(vocabulary))
        return vocabulary

    def tokenizer_kwargs(self) -> dict[str, object]:
        """
        HF constructor kwargs that register the special strings.
        """

        return self.active_token_kwargs | {
            "extra_special_tokens": list(self.reserved_tokens),
        }
