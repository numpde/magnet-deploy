"""E01-specific admission of verified Job specification text."""

from __future__ import annotations

import unicodedata

from magnet_provider.text_provenance import UserProvidedText


MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384


class ProviderInputError(ValueError):
    """Verified specification text does not satisfy E01's input policy."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def admit_provider_input(
    specification_text: UserProvidedText,
) -> UserProvidedText:
    """Admit exact specification text under E01's narrower input policy.

    The upstream protocol boundary separately proves feed metadata, input-read
    metadata, measured bytes, and UTF-8 agree. This function owns only E01's
    narrower size and control-character policy.
    """

    _require_freeform_text(specification_text)
    return specification_text


def _require_freeform_text(text: object) -> None:
    if type(text) is not str:
        raise ProviderInputError("invalid_text", "Cannot prepare the analysis input: text is required.")
    if not text:
        raise ProviderInputError("invalid_text", "Cannot prepare the analysis input: the text is empty.")
    try:
        byte_length = len(text.encode("utf-8", errors="strict"))
    except UnicodeEncodeError as error:
        raise ProviderInputError(
            "invalid_text",
            f"Cannot prepare the analysis input: U+{ord(text[error.start]):04X} at character position {error.start + 1} (counting from 1) cannot be encoded as UTF-8.",
        ) from None
    if byte_length > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise ProviderInputError(
            "text_too_large",
            f"Cannot prepare the analysis input: text has {byte_length} UTF-8 bytes; the limit is {MAX_PROVIDER_INPUT_TEXT_BYTES}.",
        )
    for position, character in enumerate(text, start=1):
        if unicodedata.category(character) in {"Cc", "Cf"} and character not in {"\n", "\t"}:
            raise ProviderInputError(
                "text_contains_forbidden_character",
                f"Cannot prepare the analysis input: forbidden control or formatting character U+{ord(character):04X} at character position {position} (counting from 1); U+000A (line feed) and U+0009 (tab) are permitted.",
            )
