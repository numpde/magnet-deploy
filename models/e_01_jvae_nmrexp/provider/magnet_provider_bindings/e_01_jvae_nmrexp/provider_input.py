"""E01-specific admission of verified Job specification text."""

from __future__ import annotations

import unicodedata

from magnet_provider.text_provenance import UserProvidedText


MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384


class ProviderInputError(ValueError):
    """Verified specification text does not satisfy E01's input policy."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider input rejected: {reason}")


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
    if type(text) is not str or not text:
        raise ProviderInputError("invalid_text")
    try:
        byte_length = len(text.encode("utf-8", errors="strict"))
    except UnicodeEncodeError:
        raise ProviderInputError("invalid_text") from None
    if byte_length > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise ProviderInputError("text_too_large")
    if any(
        character == "\x00"
        or (unicodedata.category(character) in {"Cc", "Cf"} and character not in {"\n", "\t"})
        for character in text
    ):
        raise ProviderInputError("text_contains_forbidden_character")
