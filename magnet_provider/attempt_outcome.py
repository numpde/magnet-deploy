"""Exact terminal command construction and producer field validation."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass
import re

from provider_core.attempt_response import require_attempt_ref
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.failure_message import (
    MAX_FAILURE_MESSAGE_CHARS,
    is_failure_message,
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
_FAILURE_CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", re.ASCII)


class AttemptOutcomeError(ValueError):
    """A terminal command or producer field violates its contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt outcome rejected: {reason}")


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

    if not is_failure_message(value):
        raise AttemptOutcomeError("invalid_failure_message")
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


def require_maximum_result_bytes(value: object, /) -> int:
    """Return one result ceiling within the canonical transport bound."""

    if (
        type(value) is not int
        or value < 1
        or value > MAX_CANONICAL_RESULT_BYTES
    ):
        raise AttemptOutcomeError("invalid_maximum_result_bytes")
    return value


def _validate_complete_command(value: PreparedAttemptComplete) -> None:
    if type(value.canonical_body) is not bytes:
        raise AttemptOutcomeError("canonical_body_type")
    expected = _complete_body(
        execution_attempt_ref=value.execution_attempt_ref,
        result_schema_id=value.result_schema_id,
        canonical_result=value.canonical_result,
    )
    if value.canonical_body != expected:
        raise AttemptOutcomeError("canonical_body_mismatch")


def _validate_fail_command(value: PreparedAttemptFail) -> None:
    if type(value.canonical_body) is not bytes:
        raise AttemptOutcomeError("canonical_body_type")
    expected = _fail_body(
        execution_attempt_ref=value.execution_attempt_ref,
        failure_code=value.failure_code,
        failure_message=value.failure_message,
    )
    if value.canonical_body != expected:
        raise AttemptOutcomeError("canonical_body_mismatch")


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
    try:
        require_attempt_ref(value)
    except ValueError:
        raise AttemptOutcomeError("invalid_execution_attempt_ref") from None
    return value


def _require_result_bytes(value: object) -> None:
    if type(value) is not bytes or not value:
        raise AttemptOutcomeError("invalid_canonical_result")
    if len(value) > MAX_CANONICAL_RESULT_BYTES:
        raise AttemptOutcomeError("canonical_result_too_large")
