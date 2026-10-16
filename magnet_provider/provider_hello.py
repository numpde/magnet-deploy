"""Prepare and bind the provider's complete directory presentation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.protocol_values import parse_api_utc_timestamp
from magnet_provider.resource_ref import is_provider_ref


PROVIDER_HELLO_REQUEST_SCHEMA_ID = "nmr.provider.hello_request.v1"
PROVIDER_HELLO_RESPONSE_SCHEMA_ID = "nmr.provider.hello_response.v1"
MAX_PROVIDER_HELLO_RESPONSE_BYTES = 65_536

_MAX_DISPLAY_NAME_CHARACTERS = 128
MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS = 1_024
_MAX_ANALYSIS_OFFERINGS = 64
_RESPONSE_FIELDS = {"accepted_at", "provider_ref", "schema_id"}


class ProviderHelloError(ValueError):
    """The local presentation, publication, or untrusted receipt is invalid."""

    def __init__(self, reason: str, *, detail: str | None = None) -> None:
        """Keep the stable reason separate from reviewed input-free explanations.

        Only local presentation validators supply detail; response parsing
        retains reason codes without copying untrusted response contents.
        """
        self.reason = reason
        self.detail = detail
        super().__init__(f"provider hello failed: {reason}")


class ProviderHelloRejected(ProviderHelloError):
    """The API rejected directory publication because a resource was not found."""

    def __init__(self) -> None:
        super().__init__("request_rejected")


@dataclass(frozen=True, slots=True)
class ProviderHelloUnavailable:
    """No authoritative hello receipt was available."""


@dataclass(frozen=True, slots=True)
class ProviderHelloAnalysisOffering:
    analysis_kind_ref: str
    description: str

    def __post_init__(self) -> None:
        if not is_analysis_kind_ref(self.analysis_kind_ref):
            raise ProviderHelloError("invalid_analysis_kind_ref")
        _require_text(
            self.description,
            maximum_characters=MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
            reason="invalid_analysis_description",
            field="analysis offering description",
        )


@dataclass(frozen=True, slots=True)
class PreparedProviderHello:
    provider_ref: str
    canonical_body: bytes


def prepare_provider_hello(
    *,
    provider_ref: str,
    display_name: str,
    description: str,
    analysis_offerings: tuple[ProviderHelloAnalysisOffering, ...],
) -> PreparedProviderHello:
    """Prepare one complete presentation snapshot in caller-supplied order."""

    if not is_provider_ref(provider_ref):
        raise ProviderHelloError(
            "invalid_provider_ref",
            detail="Cannot prepare provider announcement: the provider reference has an invalid resource-reference format.",
        )
    _require_text(
        display_name,
        maximum_characters=_MAX_DISPLAY_NAME_CHARACTERS,
        reason="invalid_display_name",
        field="provider display name",
    )
    _require_text(
        description,
        maximum_characters=MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
        reason="invalid_description",
        field="provider description",
    )
    if type(analysis_offerings) is not tuple:
        raise ProviderHelloError(
            "invalid_analysis_offerings",
            detail="Cannot prepare provider announcement: analysis offerings must be a tuple of validated offering records.",
        )
    if len(analysis_offerings) > _MAX_ANALYSIS_OFFERINGS:
        raise ProviderHelloError(
            "too_many_analysis_offerings",
            detail=f"Cannot prepare provider announcement: it contains {len(analysis_offerings)} offerings; the limit is {_MAX_ANALYSIS_OFFERINGS}.",
        )
    if any(
        type(item) is not ProviderHelloAnalysisOffering
        for item in analysis_offerings
    ):
        raise ProviderHelloError(
            "invalid_analysis_offerings",
            detail="Cannot prepare provider announcement: each analysis offering must be a validated offering record.",
        )
    refs = tuple(item.analysis_kind_ref for item in analysis_offerings)
    if len(set(refs)) != len(refs):
        raise ProviderHelloError(
            "duplicate_analysis_kind_ref",
            detail="Cannot prepare provider announcement: more than one offering names the same analysis kind.",
        )
    body = canonical_json_bytes(
        {
            "analysis_offerings": [
                {
                    "analysis_kind_ref": item.analysis_kind_ref,
                    "description": item.description,
                }
                for item in analysis_offerings
            ],
            "description": description,
            "display_name": display_name,
            "schema_id": PROVIDER_HELLO_REQUEST_SCHEMA_ID,
        }
    )
    return PreparedProviderHello(provider_ref, body)


def parse_provider_hello_response(
    response_bytes: bytes,
    *,
    command: PreparedProviderHello,
) -> datetime:
    """Return the server acceptance time from one identity-bound receipt."""

    if type(response_bytes) is not bytes:
        raise ProviderHelloError("invalid_response_type")
    if len(response_bytes) > MAX_PROVIDER_HELLO_RESPONSE_BYTES:
        raise ProviderHelloError("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise ProviderHelloError("invalid_response_json") from None
    if type(document) is not dict or set(document) != _RESPONSE_FIELDS:
        raise ProviderHelloError("invalid_response_shape")
    if document["schema_id"] != PROVIDER_HELLO_RESPONSE_SCHEMA_ID:
        raise ProviderHelloError("wrong_response_schema_id")
    if not is_provider_ref(document["provider_ref"]):
        raise ProviderHelloError("invalid_response_provider_ref")
    accepted_at = parse_api_utc_timestamp(document["accepted_at"])
    if accepted_at is None:
        raise ProviderHelloError("invalid_accepted_at")
    if document["provider_ref"] != command.provider_ref:
        raise ProviderHelloError("provider_ref_mismatch")
    return accepted_at


def _require_text(
    value: object, *, maximum_characters: int, reason: str, field: str,
) -> None:
    """Explain the rejected constraint without reproducing presentation contents."""

    prefix = f"Cannot prepare provider announcement: {field}"
    if type(value) is not str:
        raise ProviderHelloError(reason, detail=f"{prefix} must be a string.")
    if not value:
        raise ProviderHelloError(reason, detail=f"{prefix} must not be empty.")
    if len(value) > maximum_characters:
        raise ProviderHelloError(
            reason,
            detail=f"{prefix} contains {len(value)} characters; the limit is {maximum_characters}.",
        )
    for position, character in enumerate(value, start=1):
        if character == "\0" or 0xD800 <= ord(character) <= 0xDFFF:
            raise ProviderHelloError(
                reason,
                detail=(
                    f"{prefix} contains forbidden Unicode U+{ord(character):04X} "
                    f"at character {position}, counted from 1. "
                    "NUL and surrogate code points are not permitted."
                ),
            )
