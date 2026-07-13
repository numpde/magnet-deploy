"""Exact command and response values for Server A attempt outcomes."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import re

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_complete_command_request.v1"
)
ATTEMPT_FAIL_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_fail_command_request.v1"
)
ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID = (
    "nmr.provider.execution_attempt_complete_response.v1"
)
ATTEMPT_FAIL_RESPONSE_SCHEMA_ID = "nmr.provider.execution_attempt_fail_response.v1"
# Bound to generated pinned route facts by test_protocol_projection.py.
MAX_ATTEMPT_COMPLETE_BODY_BYTES = 1_048_576
MAX_ATTEMPT_FAIL_BODY_BYTES = 4_096
# Provider-owned defensive response bounds; Server A declares no response cap.
MAX_RESULT_SCHEMA_ID_BYTES = 1_024
# Fixed envelope + maximum refs/fingerprint/integer/timestamp/schema, allowing
# every accepted schema-id byte to require one additional JSON escape byte.
MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES = 2_551
_MAX_FAILURE_TEXT_BYTES = MAX_ATTEMPT_FAIL_BODY_BYTES
# Any pair accepted in a 4,096-byte fail command fits after replacing the
# command's fixed envelope with the longest response envelope (+55 bytes).
MAX_ATTEMPT_FAIL_RESPONSE_BYTES = 4_151

_EXECUTION_ATTEMPT_REF = re.compile(
    r"execution_attempt:sha256:[0-9a-f]{64}",
    re.ASCII,
)
_ANALYSIS_RESULT_REF = re.compile(r"analysis_result:sha256:[0-9a-f]{64}", re.ASCII)
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_SERVER_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?Z",
    re.ASCII,
)
_COMPLETE_RESPONSE_FIELDS = {
    "analysis_result_ref",
    "committed_at",
    "execution_attempt_ref",
    "replayed",
    "result_byte_length",
    "result_fingerprint",
    "result_schema_id",
    "schema_id",
}
_FAIL_RESPONSE_FIELDS = {
    "committed_at",
    "execution_attempt_ref",
    "failure_code",
    "failure_message",
    "replayed",
    "schema_id",
}


class AttemptOutcomeError(ValueError):
    """A local command or untrusted outcome response violates its contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt outcome rejected: {reason}")


class InvalidCompleteResponse(AttemptOutcomeError):
    """An untrusted complete response is not structurally safe evidence."""


@dataclass(frozen=True, slots=True)
class ValidatedCompleteResponse:
    execution_attempt_ref: str
    analysis_result_ref: str
    result_schema_id: str
    result_fingerprint: str
    result_byte_length: int
    committed_at: datetime
    replayed: bool

    def __post_init__(self) -> None:
        _snapshot_complete_response(self)


@dataclass(frozen=True, slots=True)
class AttemptCompleteReceipt:
    execution_attempt_ref: str
    analysis_result_ref: str
    committed_at: datetime
    replayed: bool

    def __post_init__(self) -> None:
        _snapshot_complete_receipt(self)


class CompleteResponseDrift(AttemptOutcomeError):
    """A safe complete response contradicts the retained complete command."""

    def __init__(self, reason: str, *, response: ValidatedCompleteResponse) -> None:
        _snapshot_complete_response(response)
        self.response = response
        super().__init__(reason)


class InvalidFailResponse(AttemptOutcomeError):
    """An untrusted fail response is not structurally safe evidence."""


@dataclass(frozen=True, slots=True)
class AttemptFailReceipt:
    execution_attempt_ref: str
    committed_at: datetime
    replayed: bool

    def __post_init__(self) -> None:
        _snapshot_fail_receipt(self)


class FailResponseDrift(AttemptOutcomeError):
    """A safe fail response contradicts the retained fail command."""


@dataclass(frozen=True, slots=True)
class PreparedAttemptComplete:
    execution_attempt_ref: str
    result_schema_id: str
    canonical_result: bytes
    canonical_body: bytes

    def __post_init__(self) -> None:
        _snapshot_complete(self)


@dataclass(frozen=True, slots=True)
class PreparedAttemptFail:
    execution_attempt_ref: str
    failure_code: str
    failure_message: str
    canonical_body: bytes

    def __post_init__(self) -> None:
        _snapshot_fail(self)


def prepare_attempt_complete(
    *,
    execution_attempt_ref: str,
    result_schema_id: str,
    canonical_result: bytes,
) -> PreparedAttemptComplete:
    """Prepare the sole complete body that every delivery retry must reuse."""

    body = _complete_body(
        execution_attempt_ref=execution_attempt_ref,
        result_schema_id=result_schema_id,
        canonical_result=canonical_result,
    )
    return PreparedAttemptComplete(
        execution_attempt_ref=execution_attempt_ref,
        result_schema_id=result_schema_id,
        canonical_result=canonical_result,
        canonical_body=body,
    )


def maximum_complete_result_bytes(*, result_schema_id: str) -> int:
    """Return the exact largest opaque result that fits this schema's envelope."""

    # Every execution-attempt ref has the same encoded width. A one-byte result
    # exposes the fixed canonical envelope without allocating a ceiling-sized
    # buffer; base64 contributes exactly four bytes per complete three-byte
    # source group.
    sample_body = _complete_body(
        execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
        result_schema_id=result_schema_id,
        canonical_result=b"x",
    )
    fixed_body_bytes = len(sample_body) - 4
    available_base64_bytes = MAX_ATTEMPT_COMPLETE_BODY_BYTES - fixed_body_bytes
    return 3 * (available_base64_bytes // 4)


def prepare_attempt_fail(
    *,
    execution_attempt_ref: str,
    failure_code: str,
    failure_message: str,
) -> PreparedAttemptFail:
    """Prepare the sole fail body that every delivery retry must reuse."""

    body = _fail_body(
        execution_attempt_ref=execution_attempt_ref,
        failure_code=failure_code,
        failure_message=failure_message,
    )
    return PreparedAttemptFail(
        execution_attempt_ref=execution_attempt_ref,
        failure_code=failure_code,
        failure_message=failure_message,
        canonical_body=body,
    )


def parse_attempt_complete_response(
    response_bytes: bytes,
    *,
    command: PreparedAttemptComplete,
) -> AttemptCompleteReceipt:
    """Return a command-bound complete receipt or bounded drift evidence."""

    snapshot = _snapshot_complete(command)
    expected_fingerprint = _fingerprint(snapshot[2])
    if type(response_bytes) is not bytes:
        raise InvalidCompleteResponse("response_type")
    if len(response_bytes) > MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES:
        raise InvalidCompleteResponse("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise InvalidCompleteResponse("invalid_response_json") from None
    if type(document) is not dict or set(document) != _COMPLETE_RESPONSE_FIELDS:
        raise InvalidCompleteResponse("invalid_response_shape")
    if document["schema_id"] != ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID:
        raise InvalidCompleteResponse("wrong_response_schema_id")

    try:
        response = ValidatedCompleteResponse(
            execution_attempt_ref=document["execution_attempt_ref"],
            analysis_result_ref=document["analysis_result_ref"],
            result_schema_id=document["result_schema_id"],
            result_fingerprint=document["result_fingerprint"],
            result_byte_length=document["result_byte_length"],
            committed_at=_parse_server_timestamp(document["committed_at"]),
            replayed=document["replayed"],
        )
    except AttemptOutcomeError as exc:
        raise InvalidCompleteResponse(exc.reason) from None

    response_relative_ref = _analysis_result_ref_for(
        execution_attempt_ref=response.execution_attempt_ref,
        result_schema_id=response.result_schema_id,
        result_fingerprint=response.result_fingerprint,
    )
    if response.analysis_result_ref != response_relative_ref:
        raise CompleteResponseDrift("incoherent_analysis_result_ref", response=response)
    if response.execution_attempt_ref != snapshot[0]:
        raise CompleteResponseDrift("execution_attempt_ref_mismatch", response=response)
    if response.result_schema_id != snapshot[1]:
        raise CompleteResponseDrift("result_schema_id_mismatch", response=response)
    if response.result_fingerprint != expected_fingerprint:
        raise CompleteResponseDrift("result_fingerprint_mismatch", response=response)
    if response.result_byte_length != len(snapshot[2]):
        raise CompleteResponseDrift("result_byte_length_mismatch", response=response)
    return AttemptCompleteReceipt(
        execution_attempt_ref=response.execution_attempt_ref,
        analysis_result_ref=response.analysis_result_ref,
        committed_at=response.committed_at,
        replayed=response.replayed,
    )


def parse_attempt_fail_response(
    response_bytes: bytes,
    *,
    command: PreparedAttemptFail,
) -> AttemptFailReceipt:
    """Return a command-bound fail receipt without retaining returned text."""

    snapshot = _snapshot_fail(command)
    if type(response_bytes) is not bytes:
        raise InvalidFailResponse("response_type")
    if len(response_bytes) > MAX_ATTEMPT_FAIL_RESPONSE_BYTES:
        raise InvalidFailResponse("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise InvalidFailResponse("invalid_response_json") from None
    if type(document) is not dict or set(document) != _FAIL_RESPONSE_FIELDS:
        raise InvalidFailResponse("invalid_response_shape")
    if document["schema_id"] != ATTEMPT_FAIL_RESPONSE_SCHEMA_ID:
        raise InvalidFailResponse("wrong_response_schema_id")

    try:
        response = _validated_fail_response(document)
    except AttemptOutcomeError as exc:
        raise InvalidFailResponse(exc.reason) from None
    if response[0] != snapshot[0]:
        raise FailResponseDrift("execution_attempt_ref_mismatch")
    if response[1] != snapshot[1]:
        raise FailResponseDrift("failure_code_mismatch")
    if response[2] != snapshot[2]:
        raise FailResponseDrift("failure_message_mismatch")
    return AttemptFailReceipt(
        execution_attempt_ref=response[0],
        committed_at=response[3],
        replayed=response[4],
    )


def _snapshot_complete(
    value: object,
) -> tuple[str, str, bytes, bytes]:
    if type(value) is not PreparedAttemptComplete:
        raise AttemptOutcomeError("complete_command_type")
    if type(value.canonical_body) is not bytes:
        raise AttemptOutcomeError("canonical_body_type")
    expected = _complete_body(
        execution_attempt_ref=value.execution_attempt_ref,
        result_schema_id=value.result_schema_id,
        canonical_result=value.canonical_result,
    )
    if value.canonical_body != expected:
        raise AttemptOutcomeError("canonical_body_mismatch")
    return (
        value.execution_attempt_ref,
        value.result_schema_id,
        value.canonical_result,
        value.canonical_body,
    )


def _snapshot_fail(value: object) -> tuple[str, str, str, bytes]:
    if type(value) is not PreparedAttemptFail:
        raise AttemptOutcomeError("fail_command_type")
    if type(value.canonical_body) is not bytes:
        raise AttemptOutcomeError("canonical_body_type")
    expected = _fail_body(
        execution_attempt_ref=value.execution_attempt_ref,
        failure_code=value.failure_code,
        failure_message=value.failure_message,
    )
    if value.canonical_body != expected:
        raise AttemptOutcomeError("canonical_body_mismatch")
    return (
        value.execution_attempt_ref,
        value.failure_code,
        value.failure_message,
        value.canonical_body,
    )


def _snapshot_complete_response(value: object) -> tuple[object, ...]:
    if type(value) is not ValidatedCompleteResponse:
        raise AttemptOutcomeError("validated_complete_response_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_analysis_result_ref(value.analysis_result_ref)
    _require_text(
        "result_schema_id",
        value.result_schema_id,
        max_bytes=MAX_RESULT_SCHEMA_ID_BYTES,
    )
    _require_fingerprint(value.result_fingerprint)
    _require_positive_int(
        "result_byte_length",
        value.result_byte_length,
        maximum=MAX_ATTEMPT_COMPLETE_BODY_BYTES,
    )
    _require_utc_datetime("committed_at", value.committed_at)
    if type(value.replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")
    return (
        value.execution_attempt_ref,
        value.analysis_result_ref,
        value.result_schema_id,
        value.result_fingerprint,
        value.result_byte_length,
        value.committed_at,
        value.replayed,
    )


def _snapshot_complete_receipt(value: object) -> tuple[object, ...]:
    if type(value) is not AttemptCompleteReceipt:
        raise AttemptOutcomeError("complete_receipt_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_analysis_result_ref(value.analysis_result_ref)
    _require_utc_datetime("committed_at", value.committed_at)
    if type(value.replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")
    return (
        value.execution_attempt_ref,
        value.analysis_result_ref,
        value.committed_at,
        value.replayed,
    )


def _snapshot_fail_receipt(value: object) -> tuple[object, ...]:
    if type(value) is not AttemptFailReceipt:
        raise AttemptOutcomeError("fail_receipt_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_utc_datetime("committed_at", value.committed_at)
    if type(value.replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")
    return (
        value.execution_attempt_ref,
        value.committed_at,
        value.replayed,
    )


def _validated_fail_response(
    document: dict[str, object],
) -> tuple[str, str, str, datetime, bool]:
    execution_attempt_ref = _require_execution_attempt_ref(
        document["execution_attempt_ref"]
    )
    failure_code = _require_text(
        "failure_code",
        document["failure_code"],
        max_bytes=_MAX_FAILURE_TEXT_BYTES,
    )
    failure_message = _require_text(
        "failure_message",
        document["failure_message"],
        max_bytes=_MAX_FAILURE_TEXT_BYTES,
    )
    replayed = document["replayed"]
    committed_at = _parse_server_timestamp(document["committed_at"])
    if type(replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")
    return (
        execution_attempt_ref,
        failure_code,
        failure_message,
        committed_at,
        replayed,
    )


def _analysis_result_ref_for(
    *,
    execution_attempt_ref: str,
    result_schema_id: str,
    result_fingerprint: str,
) -> str:
    material = canonical_json_bytes(
        {
            "execution_attempt_ref": execution_attempt_ref,
            "result_fingerprint": result_fingerprint,
            "result_schema_id": result_schema_id,
        }
    )
    return "analysis_result:" + _fingerprint(material)


def _fingerprint(value: bytes) -> str:
    return "sha256:" + sha256(value).hexdigest()


def _complete_body(
    *,
    execution_attempt_ref: str,
    result_schema_id: str,
    canonical_result: bytes,
) -> bytes:
    _require_execution_attempt_ref(execution_attempt_ref)
    _require_text(
        "result_schema_id",
        result_schema_id,
        max_bytes=MAX_RESULT_SCHEMA_ID_BYTES,
    )
    _require_result_bytes(canonical_result)
    body = canonical_json_bytes(
        {
            "canonical_result_base64": b64encode(canonical_result).decode("ascii"),
            "execution_attempt_ref": execution_attempt_ref,
            "result_schema_id": result_schema_id,
            "schema_id": ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
        }
    )
    if len(body) > MAX_ATTEMPT_COMPLETE_BODY_BYTES:
        raise AttemptOutcomeError("complete_body_too_large")
    return body


def _fail_body(
    *,
    execution_attempt_ref: str,
    failure_code: str,
    failure_message: str,
) -> bytes:
    _require_execution_attempt_ref(execution_attempt_ref)
    _require_text(
        "failure_code",
        failure_code,
        max_bytes=MAX_ATTEMPT_FAIL_BODY_BYTES,
    )
    _require_text(
        "failure_message",
        failure_message,
        max_bytes=MAX_ATTEMPT_FAIL_BODY_BYTES,
    )
    body = canonical_json_bytes(
        {
            "execution_attempt_ref": execution_attempt_ref,
            "failure_code": failure_code,
            "failure_message": failure_message,
            "schema_id": ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
        }
    )
    if len(body) > MAX_ATTEMPT_FAIL_BODY_BYTES:
        raise AttemptOutcomeError("fail_body_too_large")
    return body


def _require_execution_attempt_ref(value: object) -> str:
    if type(value) is not str or _EXECUTION_ATTEMPT_REF.fullmatch(value) is None:
        raise AttemptOutcomeError("invalid_execution_attempt_ref")
    return value


def _require_analysis_result_ref(value: object) -> None:
    if type(value) is not str or _ANALYSIS_RESULT_REF.fullmatch(value) is None:
        raise AttemptOutcomeError("invalid_analysis_result_ref")


def _require_fingerprint(value: object) -> None:
    if type(value) is not str or _FINGERPRINT.fullmatch(value) is None:
        raise AttemptOutcomeError("invalid_result_fingerprint")


def _require_positive_int(name: str, value: object, *, maximum: int) -> None:
    if type(value) is not int or value < 1 or value > maximum:
        raise AttemptOutcomeError(f"invalid_{name}")


def _require_text(name: str, value: object, *, max_bytes: int) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise AttemptOutcomeError(f"invalid_{name}")
    # Character length is a zero-allocation lower bound for UTF-8 byte length.
    if len(value) > max_bytes or not value.isprintable():
        raise AttemptOutcomeError(f"invalid_{name}")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise AttemptOutcomeError(f"invalid_{name}") from None
    if len(encoded) > max_bytes:
        raise AttemptOutcomeError(f"invalid_{name}")
    return value


def _require_result_bytes(value: object) -> None:
    if type(value) is not bytes or not value:
        raise AttemptOutcomeError("invalid_canonical_result")
    # The full request is smaller than this only after base64 expansion; this
    # cheap guard prevents obviously oversized collaborator output from being
    # copied before the exact envelope check below.
    if len(value) > MAX_ATTEMPT_COMPLETE_BODY_BYTES:
        raise AttemptOutcomeError("complete_body_too_large")


def _parse_server_timestamp(value: object) -> datetime:
    if type(value) is not str or _SERVER_UTC_TIMESTAMP.fullmatch(value) is None:
        raise AttemptOutcomeError("invalid_committed_at")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise AttemptOutcomeError("invalid_committed_at") from None
    _require_utc_datetime("committed_at", parsed)
    return parsed


def _require_utc_datetime(name: str, value: object) -> None:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise AttemptOutcomeError(f"invalid_{name}")
