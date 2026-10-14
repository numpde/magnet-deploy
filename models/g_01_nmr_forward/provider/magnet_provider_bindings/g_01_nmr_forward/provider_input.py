"""Admit bounded freeform prediction requests using E02's text policy."""

import unicodedata

from magnet_provider.text_provenance import UserProvidedText


MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384


class SourceTextError(ValueError):
    """Source text cannot be sent to the interpreter under the input policy."""


def admit_source_text(value: UserProvidedText, /) -> UserProvidedText:
    if type(value) is not str:
        raise SourceTextError("Cannot prepare the prediction request: text is required.")
    if not value:
        raise SourceTextError("Cannot prepare the prediction request: the text is empty.")
    try:
        byte_length = len(value.encode("utf-8", errors="strict"))
    except UnicodeEncodeError as error:
        raise SourceTextError(
            f"Cannot prepare the prediction request: U+{ord(value[error.start]):04X} at character position {error.start + 1} (counting from 1) cannot be encoded as UTF-8."
        ) from None
    if byte_length > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise SourceTextError(
            f"Cannot prepare the prediction request: text has {byte_length} UTF-8 bytes; the limit is {MAX_PROVIDER_INPUT_TEXT_BYTES}."
        )
    for position, character in enumerate(value, start=1):
        if unicodedata.category(character) in {"Cc", "Cf"} and character not in {"\n", "\t"}:
            raise SourceTextError(
                f"Cannot prepare the prediction request: forbidden control or formatting character U+{ord(character):04X} at character position {position} (counting from 1); U+000A (line feed) and U+0009 (tab) are permitted."
            )
    return value
