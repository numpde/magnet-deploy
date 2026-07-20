"""Exact command and response values for Server A attempt outcomes."""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import re

from magnet_provider.attempt_start import is_execution_attempt_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_complete_request.v1"
)
ATTEMPT_FAIL_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_fail_request.v1"
)
ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID = (
    "nmr.provider.execution_attempt_complete_response.v1"
)
ATTEMPT_FAIL_RESPONSE_SCHEMA_ID = "nmr.provider.execution_attempt_fail_response.v1"
MAX_CANONICAL_RESULT_BYTES = 786_432
MAX_RESULT_SCHEMA_ID_CHARS = 1_024
MAX_FAILURE_CODE_CHARS = 128
MAX_FAILURE_MESSAGE_CHARS = 1_024
MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES = 65_536
MAX_ATTEMPT_FAIL_RESPONSE_BYTES = 65_536

_ANALYSIS_RESULT_REF = re.compile(r"analysis_result:sha256:[0-9a-f]{64}", re.ASCII)
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_FAILURE_CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", re.ASCII)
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
_COMPLETE_REQUEST_FIELDS = {
    "canonical_result_base64",
    "execution_attempt_ref",
    "result_schema_id",
    "schema_id",
}
_FAIL_REQUEST_FIELDS = {
    "execution_attempt_ref",
    "failure_code",
    "failure_message",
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
        _validate_complete_response(self)


@dataclass(frozen=True, slots=True)
class AttemptCompleteReceipt:
    execution_attempt_ref: str
    analysis_result_ref: str
    committed_at: datetime
    replayed: bool

    def __post_init__(self) -> None:
        _validate_complete_receipt(self)


class CompleteResponseDrift(AttemptOutcomeError):
    """A safe complete response contradicts the retained complete command."""

    def __init__(self, reason: str, *, response: ValidatedCompleteResponse) -> None:
        if type(response) is not ValidatedCompleteResponse:
            raise AttemptOutcomeError("validated_complete_response_type")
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
        _validate_fail_receipt(self)


class FailResponseDrift(AttemptOutcomeError):
    """A safe fail response contradicts the retained fail command."""


@dataclass(frozen=True, slots=True)
class PreparedAttemptComplete:
    execution_attempt_ref: str
    result_schema_id: str
    canonical_result: bytes
    canonical_body: bytes

    def __post_init__(self) -> None:
        _validate_complete_command(self)


@dataclass(frozen=True, slots=True)
class PreparedAttemptFail:
    execution_attempt_ref: str
    failure_code: str
    failure_message: str
    canonical_body: bytes

    def __post_init__(self) -> None:
        _validate_fail_command(self)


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


def restore_attempt_complete(canonical_body: bytes) -> PreparedAttemptComplete:
    """Restore a prepared complete command from its exact persisted bytes."""

    document = _parse_persisted_request(
        canonical_body,
        fields=_COMPLETE_REQUEST_FIELDS,
        schema_id=ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    )
    encoded_result = document["canonical_result_base64"]
    if type(encoded_result) is not str:
        raise AttemptOutcomeError("invalid_canonical_result_base64")
    try:
        canonical_result = b64decode(encoded_result, validate=True)
    except ValueError:
        raise AttemptOutcomeError("invalid_canonical_result_base64") from None
    command = prepare_attempt_complete(
        execution_attempt_ref=document["execution_attempt_ref"],
        result_schema_id=document["result_schema_id"],
        canonical_result=canonical_result,
    )
    if command.canonical_body != canonical_body:
        raise AttemptOutcomeError("canonical_body_mismatch")
    return command


def restore_attempt_fail(canonical_body: bytes) -> PreparedAttemptFail:
    """Restore a prepared fail command from its exact persisted bytes."""

    document = _parse_persisted_request(
        canonical_body,
        fields=_FAIL_REQUEST_FIELDS,
        schema_id=ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    )
    command = prepare_attempt_fail(
        execution_attempt_ref=document["execution_attempt_ref"],
        failure_code=document["failure_code"],
        failure_message=document["failure_message"],
    )
    if command.canonical_body != canonical_body:
        raise AttemptOutcomeError("canonical_body_mismatch")
    return command


def require_failure_code(value: object) -> str:
    """Return one Server A failure-code value or reject its exact grammar."""

    if (
        type(value) is not str
        or len(value) > MAX_FAILURE_CODE_CHARS
        or _FAILURE_CODE.fullmatch(value) is None
    ):
        raise AttemptOutcomeError("invalid_failure_code")
    return value


def require_failure_message(value: object) -> str:
    """Return one Server A failure message or reject its exact bounds."""

    # Server A preserves provider diagnostics verbatim, including whitespace
    # and controls. Only its explicit NUL, surrogate, and character bounds are
    # enforced here; display sanitization belongs to authorized readers.
    if (
        type(value) is not str
        or not value
        or len(value) > MAX_FAILURE_MESSAGE_CHARS
        or "\0" in value
    ):
        raise AttemptOutcomeError("invalid_failure_message")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise AttemptOutcomeError("invalid_failure_message") from None
    return value


def require_result_schema_id(value: object) -> str:
    """Return one bounded opaque result-schema identity."""

    if (
        type(value) is not str
        or not value
        or len(value) > MAX_RESULT_SCHEMA_ID_CHARS
        or "\0" in value
    ):
        raise AttemptOutcomeError("invalid_result_schema_id")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise AttemptOutcomeError("invalid_result_schema_id") from None
    return value


def parse_attempt_complete_response(
    response_bytes: bytes,
    *,
    command: PreparedAttemptComplete,
) -> AttemptCompleteReceipt:
    """Return a command-bound complete receipt or bounded drift evidence."""

    if type(command) is not PreparedAttemptComplete:
        raise AttemptOutcomeError("complete_command_type")
    expected_fingerprint = _fingerprint(command.canonical_result)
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
    if response.execution_attempt_ref != command.execution_attempt_ref:
        raise CompleteResponseDrift("execution_attempt_ref_mismatch", response=response)
    if response.result_schema_id != command.result_schema_id:
        raise CompleteResponseDrift("result_schema_id_mismatch", response=response)
    if response.result_fingerprint != expected_fingerprint:
        raise CompleteResponseDrift("result_fingerprint_mismatch", response=response)
    if response.result_byte_length != len(command.canonical_result):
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

    if type(command) is not PreparedAttemptFail:
        raise AttemptOutcomeError("fail_command_type")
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
    if response[0] != command.execution_attempt_ref:
        raise FailResponseDrift("execution_attempt_ref_mismatch")
    if response[1] != command.failure_code:
        raise FailResponseDrift("failure_code_mismatch")
    if response[2] != command.failure_message:
        raise FailResponseDrift("failure_message_mismatch")
    return AttemptFailReceipt(
        execution_attempt_ref=response[0],
        committed_at=response[3],
        replayed=response[4],
    )


def _validate_complete_command(value: object) -> None:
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


def _parse_persisted_request(
    canonical_body: bytes,
    *,
    fields: set[str],
    schema_id: str,
) -> dict[str, object]:
    if type(canonical_body) is not bytes:
        raise AttemptOutcomeError("canonical_body_type")
    try:
        document = parse_canonical_json_bytes(canonical_body)
    except CanonicalJsonDecodeError:
        raise AttemptOutcomeError("invalid_canonical_body") from None
    if type(document) is not dict or set(document) != fields:
        raise AttemptOutcomeError("invalid_canonical_body_shape")
    if document["schema_id"] != schema_id:
        raise AttemptOutcomeError("wrong_canonical_body_schema_id")
    return document


def _validate_fail_command(value: object) -> None:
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


def _validate_complete_response(value: object) -> None:
    if type(value) is not ValidatedCompleteResponse:
        raise AttemptOutcomeError("validated_complete_response_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_analysis_result_ref(value.analysis_result_ref)
    require_result_schema_id(value.result_schema_id)
    _require_fingerprint(value.result_fingerprint)
    _require_positive_int(
        "result_byte_length",
        value.result_byte_length,
        maximum=MAX_CANONICAL_RESULT_BYTES,
    )
    _require_utc_datetime("committed_at", value.committed_at)
    if type(value.replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")


def _validate_complete_receipt(value: object) -> None:
    if type(value) is not AttemptCompleteReceipt:
        raise AttemptOutcomeError("complete_receipt_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_analysis_result_ref(value.analysis_result_ref)
    _require_utc_datetime("committed_at", value.committed_at)
    if type(value.replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")


def _validate_fail_receipt(value: object) -> None:
    if type(value) is not AttemptFailReceipt:
        raise AttemptOutcomeError("fail_receipt_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_utc_datetime("committed_at", value.committed_at)
    if type(value.replayed) is not bool:
        raise AttemptOutcomeError("replayed_type")


def _validated_fail_response(
    document: dict[str, object],
) -> tuple[str, str, str, datetime, bool]:
    execution_attempt_ref = _require_execution_attempt_ref(
        document["execution_attempt_ref"]
    )
    failure_code = require_failure_code(document["failure_code"])
    failure_message = require_failure_message(document["failure_message"])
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
    require_result_schema_id(result_schema_id)
    _require_result_bytes(canonical_result)
    return canonical_json_bytes(
        {
            "canonical_result_base64": b64encode(canonical_result).decode("ascii"),
            "execution_attempt_ref": execution_attempt_ref,
            "result_schema_id": result_schema_id,
            "schema_id": ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
        }
    )


def _fail_body(
    *,
    execution_attempt_ref: str,
    failure_code: str,
    failure_message: str,
) -> bytes:
    _require_execution_attempt_ref(execution_attempt_ref)
    require_failure_code(failure_code)
    require_failure_message(failure_message)
    return canonical_json_bytes(
        {
            "execution_attempt_ref": execution_attempt_ref,
            "failure_code": failure_code,
            "failure_message": failure_message,
            "schema_id": ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
        }
    )


def _require_execution_attempt_ref(value: object) -> str:
    if not is_execution_attempt_ref(value):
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


def _require_result_bytes(value: object) -> None:
    if type(value) is not bytes or not value:
        raise AttemptOutcomeError("invalid_canonical_result")
    if len(value) > MAX_CANONICAL_RESULT_BYTES:
        raise AttemptOutcomeError("canonical_result_too_large")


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
