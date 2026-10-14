"""Admit verified freeform Job text under this implementation's policy."""

from __future__ import annotations

import unicodedata

from magnet_provider.text_provenance import UserProvidedText


MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384


class SourceTextError(ValueError):
    """Verified specification text does not satisfy the input policy."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def admit_source_text(
    specification_text: UserProvidedText,
    /,
) -> UserProvidedText:
    """Return exact freeform Job text after bounded text admission."""

    if type(specification_text) is not str:
        raise SourceTextError("invalid_text", "Cannot prepare the analysis input: text is required.")
    if not specification_text:
        raise SourceTextError("invalid_text", "Cannot prepare the analysis input: the text is empty.")
    try:
        byte_length = len(specification_text.encode("utf-8", errors="strict"))
    except UnicodeEncodeError as error:
        raise SourceTextError(
            "invalid_text",
            f"Cannot prepare the analysis input: U+{ord(specification_text[error.start]):04X} at character position {error.start + 1} (counting from 1) cannot be encoded as UTF-8.",
        ) from None
    if byte_length > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise SourceTextError(
            "text_too_large",
            f"Cannot prepare the analysis input: text has {byte_length} UTF-8 bytes; the limit is {MAX_PROVIDER_INPUT_TEXT_BYTES}.",
        )
    for position, character in enumerate(specification_text, start=1):
        if unicodedata.category(character) in {"Cc", "Cf"} and character not in {"\n", "\t"}:
            raise SourceTextError(
                "text_contains_forbidden_character",
                f"Cannot prepare the analysis input: forbidden control or formatting character U+{ord(character):04X} at character position {position} (counting from 1); U+000A (line feed) and U+0009 (tab) are permitted.",
            )
    return specification_text
