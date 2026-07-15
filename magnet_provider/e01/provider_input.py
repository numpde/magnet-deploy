"""Closed values for the e01 freeform provider contract."""

from __future__ import annotations

from dataclasses import dataclass
import unicodedata

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.job_input import JOB_INPUT_SCHEMA_ID


PROVIDER_INPUT_CONTRACT_REF = "magnet.e01.freeform.v1"
MAX_PROVIDER_INPUT_TEXT_BYTES = 16_384
# Canonical JSON leaves UTF-8 unescaped, but every accepted one-byte quote,
# backslash, LF, or HT may occupy two JSON bytes. The fixed empty envelope is
# 108 bytes, so this is the exact worst-case bound before parsing untrusted data.
MAX_CANONICAL_PROVIDER_INPUT_BYTES = 32_876


class ProviderInputError(ValueError):
    """Canonical input bytes do not satisfy the provider's freeform contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider input rejected: {reason}")


@dataclass(frozen=True, slots=True)
class ProviderFreeformInput:
    text: str

    def __post_init__(self) -> None:
        _require_freeform_text(self.text)


def parse_provider_freeform_input(canonical_bytes: bytes) -> ProviderFreeformInput:
    """Parse the exact provider payload without retaining its envelope bytes.

    The upstream protocol boundary separately proves feed metadata, input-read
    metadata, and measured bytes agree; this parser owns only payload meaning.
    """

    if type(canonical_bytes) is not bytes:
        raise ProviderInputError("input_type")
    if len(canonical_bytes) > MAX_CANONICAL_PROVIDER_INPUT_BYTES:
        raise ProviderInputError("input_too_large")

    try:
        document = parse_canonical_json_bytes(canonical_bytes)
    except CanonicalJsonDecodeError:
        raise ProviderInputError("invalid_canonical_json") from None
    if type(document) is not dict or set(document) != {"schema_id", "specification"}:
        raise ProviderInputError("invalid_envelope_shape")
    if document["schema_id"] != JOB_INPUT_SCHEMA_ID:
        raise ProviderInputError("unsupported_schema_id")
    specification = document["specification"]
    if type(specification) is not dict or set(specification) != {"contract_ref", "text"}:
        raise ProviderInputError("invalid_specification_shape")
    if specification["contract_ref"] != PROVIDER_INPUT_CONTRACT_REF:
        raise ProviderInputError("unsupported_contract_ref")
    return ProviderFreeformInput(text=specification["text"])


def _require_freeform_text(text: object) -> None:
    if type(text) is not str or not text:
        raise ProviderInputError("invalid_text")
    try:
        text_bytes = len(text.encode("utf-8", errors="strict"))
    except UnicodeEncodeError:
        text_bytes = None
    if text_bytes is None:
        text = ""
        raise ProviderInputError("invalid_text")
    if text_bytes > MAX_PROVIDER_INPUT_TEXT_BYTES:
        raise ProviderInputError("text_too_large")
    if any(
        character == "\x00"
        or (unicodedata.category(character) in {"Cc", "Cf"} and character not in {"\n", "\t"})
        for character in text
    ):
        raise ProviderInputError("text_contains_forbidden_character")
