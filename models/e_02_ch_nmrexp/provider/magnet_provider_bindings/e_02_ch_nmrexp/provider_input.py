"""Admit verified freeform Job text under this implementation's policy."""

from __future__ import annotations

import unicodedata

from magnet_provider.text_provenance import UserProvidedText


MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384


class SourceTextError(ValueError):
    """Verified specification text does not satisfy the input policy."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider input rejected: {reason}")


def admit_source_text(
    specification_text: UserProvidedText,
    /,
) -> UserProvidedText:
    """Return exact freeform Job text after bounded text admission."""

    if type(specification_text) is not str or not specification_text:
        raise SourceTextError("invalid_text")
    try:
        byte_length = len(specification_text.encode("utf-8", errors="strict"))
    except UnicodeEncodeError:
        raise SourceTextError("invalid_text") from None
    if byte_length > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise SourceTextError("text_too_large")
    if any(
        character == "\x00"
        or (
            unicodedata.category(character) in {"Cc", "Cf"}
            and character not in {"\n", "\t"}
        )
        for character in specification_text
    ):
        raise SourceTextError("text_contains_forbidden_character")
    return specification_text
