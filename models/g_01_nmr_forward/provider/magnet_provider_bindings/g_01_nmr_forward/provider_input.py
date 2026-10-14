"""Admit bounded freeform prediction requests using E02's text policy."""

import unicodedata

from magnet_provider.text_provenance import UserProvidedText


MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384


class SourceTextError(ValueError):
    """Source text cannot be sent to the interpreter under the input policy."""


def admit_source_text(value: UserProvidedText, /) -> UserProvidedText:
    if type(value) is not str or not value:
        raise SourceTextError("Prediction request text must be nonempty.")
    try:
        byte_length = len(value.encode("utf-8", errors="strict"))
    except UnicodeEncodeError:
        raise SourceTextError("Prediction request text must be valid UTF-8.") from None
    if byte_length > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise SourceTextError("Prediction request text exceeds 16384 UTF-8 bytes.")
    if any(character == "\x00" or (
        unicodedata.category(character) in {"Cc", "Cf"} and character not in {"\n", "\t"}
    ) for character in value):
        raise SourceTextError("Prediction request text contains a forbidden control or Unicode formatting character.")
    return value
