"""Exact Server A protocol values with a current runtime consumer."""

from __future__ import annotations

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass
from hashlib import sha256
import re

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.contracts import (
    PROVIDER_INPUT_SCHEMA_ID,
)
from magnet_provider.resource_ref import is_bounded_resource_ref


JOB_INPUT_READ_RESPONSE_SCHEMA_ID = "nmr.provider.job_input.read.response.v1"
# Server A's pinned public Job-create request is capped at 65,536 bytes. The
# stored canonical specification is only part of that request, so this distinct
# transport ceiling admits every possible stored input without applying the
# provider's narrower freeform policy before attempt start.
MAX_UPSTREAM_CANONICAL_INPUT_BYTES = 65_536
# 87,384 base64 bytes for that transport ceiling, plus the exact fixed response
# envelope with a maximum 1,024-byte resource ref.
MAX_JOB_INPUT_READ_RESPONSE_BYTES = 88_669
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_BASE64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?", re.ASCII)


class UpstreamProtocolError(ValueError):
    """Untrusted Server A facts violate the pinned provider protocol."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"upstream protocol rejected: {reason}")


@dataclass(frozen=True, slots=True)
class AdmittedFeedInputFacts:
    job_ref: str
    input_schema_id: str
    input_fingerprint: str
    input_byte_length: int

    def __post_init__(self) -> None:
        _require_resource_ref("job_ref", self.job_ref)
        _require_input_schema_id(self.input_schema_id)
        _require_fingerprint(self.input_fingerprint)
        _require_input_byte_length(self.input_byte_length)


@dataclass(frozen=True, slots=True)
class VerifiedCanonicalJobInput:
    job_ref: str
    input_fingerprint: str
    input_byte_length: int
    canonical_input: bytes

    def __post_init__(self) -> None:
        _require_resource_ref("job_ref", self.job_ref)
        _require_fingerprint(self.input_fingerprint)
        _require_input_byte_length(self.input_byte_length)
        if type(self.canonical_input) is not bytes:
            raise UpstreamProtocolError("canonical_input_type")
        if len(self.canonical_input) != self.input_byte_length:
            raise UpstreamProtocolError("canonical_input_byte_length_mismatch")
        measured = "sha256:" + sha256(self.canonical_input).hexdigest()
        if measured != self.input_fingerprint:
            raise UpstreamProtocolError("canonical_input_fingerprint_mismatch")
        try:
            document = parse_canonical_json_bytes(self.canonical_input)
        except CanonicalJsonDecodeError:
            raise UpstreamProtocolError("invalid_canonical_input") from None
        if type(document) is not dict or document.get("schema_id") != PROVIDER_INPUT_SCHEMA_ID:
            raise UpstreamProtocolError("canonical_input_schema_id_mismatch")


def parse_job_input_read_response(
    response_bytes: bytes,
    *,
    feed: AdmittedFeedInputFacts,
) -> VerifiedCanonicalJobInput:
    """Bind one input-read response to feed facts and its decoded bytes.

    This intentionally stops before provider freeform validation. The
    controller derives and starts the deterministic attempt from verified
    identity first; payload meaning is classified only after start succeeds.
    """

    if type(feed) is not AdmittedFeedInputFacts:
        raise UpstreamProtocolError("feed_facts_type")
    if type(response_bytes) is not bytes:
        raise UpstreamProtocolError("response_type")
    if len(response_bytes) > MAX_JOB_INPUT_READ_RESPONSE_BYTES:
        raise UpstreamProtocolError("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise UpstreamProtocolError("invalid_response_json") from None
    required = {
        "canonical_input_base64",
        "input_byte_length",
        "input_fingerprint",
        "input_schema_id",
        "job_ref",
        "schema_id",
    }
    if type(document) is not dict or set(document) != required:
        raise UpstreamProtocolError("invalid_response_shape")
    if document["schema_id"] != JOB_INPUT_READ_RESPONSE_SCHEMA_ID:
        raise UpstreamProtocolError("wrong_response_schema_id")

    job_ref = document["job_ref"]
    input_schema_id = document["input_schema_id"]
    input_fingerprint = document["input_fingerprint"]
    input_byte_length = document["input_byte_length"]
    _require_resource_ref("job_ref", job_ref)
    _require_input_schema_id(input_schema_id)
    _require_fingerprint(input_fingerprint)
    _require_input_byte_length(input_byte_length)
    if job_ref != feed.job_ref:
        raise UpstreamProtocolError("job_ref_mismatch")
    if input_schema_id != feed.input_schema_id:
        raise UpstreamProtocolError("input_schema_id_mismatch")
    if input_fingerprint != feed.input_fingerprint:
        raise UpstreamProtocolError("input_fingerprint_mismatch")
    if input_byte_length != feed.input_byte_length:
        raise UpstreamProtocolError("input_byte_length_mismatch")

    encoded = document["canonical_input_base64"]
    if type(encoded) is not str or not encoded or _BASE64.fullmatch(encoded) is None:
        raise UpstreamProtocolError("invalid_canonical_input_base64")
    try:
        canonical_input = b64decode(encoded, validate=True)
    except (Base64Error, ValueError):
        raise UpstreamProtocolError("invalid_canonical_input_base64") from None
    if b64encode(canonical_input).decode("ascii") != encoded:
        raise UpstreamProtocolError("noncanonical_input_base64")
    if len(canonical_input) != input_byte_length:
        raise UpstreamProtocolError("decoded_input_byte_length_mismatch")
    measured_fingerprint = "sha256:" + sha256(canonical_input).hexdigest()
    if measured_fingerprint != input_fingerprint:
        raise UpstreamProtocolError("decoded_input_fingerprint_mismatch")

    try:
        input_document = parse_canonical_json_bytes(canonical_input)
    except CanonicalJsonDecodeError:
        raise UpstreamProtocolError("invalid_canonical_input") from None
    if type(input_document) is not dict or input_document.get("schema_id") != input_schema_id:
        raise UpstreamProtocolError("decoded_input_schema_id_mismatch")
    return VerifiedCanonicalJobInput(
        job_ref=job_ref,
        input_fingerprint=input_fingerprint,
        input_byte_length=input_byte_length,
        canonical_input=canonical_input,
    )


def _require_resource_ref(name: str, value: object) -> None:
    if not is_bounded_resource_ref(value):
        raise UpstreamProtocolError(f"invalid_{name}")


def _require_input_schema_id(value: object) -> None:
    if value != PROVIDER_INPUT_SCHEMA_ID or type(value) is not str:
        raise UpstreamProtocolError("invalid_input_schema_id")


def _require_fingerprint(value: object) -> None:
    if type(value) is not str or _FINGERPRINT.fullmatch(value) is None:
        raise UpstreamProtocolError("invalid_input_fingerprint")


def _require_input_byte_length(value: object) -> None:
    if (
        type(value) is not int
        or value < 1
        or value > MAX_UPSTREAM_CANONICAL_INPUT_BYTES
    ):
        raise UpstreamProtocolError("invalid_input_byte_length")
