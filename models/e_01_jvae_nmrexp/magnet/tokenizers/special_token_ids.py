"""
Runtime ids for the tokenizer special-token policy.

`SpecialTokens` defines strings and vocabulary layout before construction.
`SpecialTokenIds` is the numeric counterpart used after a config or live
tokenizer has fixed the ids.
"""

from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass(frozen=True)
class SpecialTokenIds:
    """
    The special-token ids as one immutable bundle.

    The field names intentionally match config keys such as `bos_token_id`;
    `of(...)` unpacks that shared schema directly.
    """

    unk_token_id: int
    bos_token_id: int
    eos_token_id: int
    sep_token_id: int
    pad_token_id: int
    cls_token_id: int
    mask_token_id: int

    @classmethod
    def of(cls, **special) -> "SpecialTokenIds":
        return cls(
            **{
                field.name: int(special[field.name])
                for field in fields(cls)
            },
        )

    def by_name(self) -> dict[str, int]:
        return {
            field.name: getattr(self, field.name)
            for field in fields(self)
        }

    @property
    def forbidden_token_ids(self) -> tuple[int, ...]:
        """
        Structural specials that are never molecule-output tokens.

        EOS and UNK are omitted intentionally: EOS terminates output, and UNK is
        a visible unknown-fragment placeholder.
        """

        return (
            self.bos_token_id,
            self.sep_token_id,
            self.pad_token_id,
            self.cls_token_id,
            self.mask_token_id,
        )

    @property
    def stripped_decode_token_ids(self) -> tuple[int, ...]:
        """
        Specials hidden when turning generated ids into visible text.

        EOS is included here because it is a control marker for display, even
        though it remains legal as a supervised/generated output token.
        """

        return (
            self.bos_token_id,
            self.eos_token_id,
            self.sep_token_id,
            self.pad_token_id,
            self.cls_token_id,
            self.mask_token_id,
        )
