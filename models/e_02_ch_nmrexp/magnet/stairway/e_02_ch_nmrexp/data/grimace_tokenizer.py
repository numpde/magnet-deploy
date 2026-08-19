"""Check the fitted GRIMACE tokenizer against E02's configured token contract."""

from __future__ import annotations

from collections.abc import Mapping
from magnet.tokenizers.from_inventory import FromInventoryTokenizer
from magnet.utils.misc import Require


def require_tokenizer_matches_config(
        tokenizer: FromInventoryTokenizer,
        *,
        expected_vocab_size: int,
        expected_special_token_ids: Mapping[str, int],
) -> None:
    """Match the fitted tokenizer to every configured token id and width."""

    Require(type(expected_vocab_size) is int) | TypeError(f"{expected_vocab_size=}")
    Require(len(tokenizer) == expected_vocab_size) | ValueError(
        f"E02 GRIMACE tokenizer has {len(tokenizer)} tokens, but the model is configured "
        f"for {expected_vocab_size}.",
    )

    actual_special_token_ids = {
        name: int(getattr(tokenizer, name))
        for name in expected_special_token_ids
    }
    expected_special_token_ids = {
        name: int(token_id)
        for name, token_id in expected_special_token_ids.items()
    }
    Require(actual_special_token_ids == expected_special_token_ids) | ValueError(
        f"E02 GRIMACE tokenizer special ids are {actual_special_token_ids}, but config "
        f"requires {expected_special_token_ids}.",
    )
