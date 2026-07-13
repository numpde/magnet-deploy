"""Exact retained commands for Server A attempt completion and failure."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass
import re

from magnet_provider.canonical_json import canonical_json_bytes


ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_complete_command_request.v1"
)
ATTEMPT_FAIL_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_fail_command_request.v1"
)
# Bound to generated pinned route facts by test_protocol_projection.py.
MAX_ATTEMPT_COMPLETE_BODY_BYTES = 1_048_576
MAX_ATTEMPT_FAIL_BODY_BYTES = 4_096

_EXECUTION_ATTEMPT_REF = re.compile(
    r"execution_attempt:sha256:[0-9a-f]{64}",
    re.ASCII,
)


class AttemptOutcomeError(ValueError):
    """A local terminal command violates the Server A handoff contract."""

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
        max_bytes=MAX_ATTEMPT_COMPLETE_BODY_BYTES,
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


def _require_execution_attempt_ref(value: object) -> None:
    if type(value) is not str or _EXECUTION_ATTEMPT_REF.fullmatch(value) is None:
        raise AttemptOutcomeError("invalid_execution_attempt_ref")


def _require_text(name: str, value: object, *, max_bytes: int) -> None:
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


def _require_result_bytes(value: object) -> None:
    if type(value) is not bytes or not value:
        raise AttemptOutcomeError("invalid_canonical_result")
    # The full request is smaller than this only after base64 expansion; this
    # cheap guard prevents obviously oversized collaborator output from being
    # copied before the exact envelope check below.
    if len(value) > MAX_ATTEMPT_COMPLETE_BODY_BYTES:
        raise AttemptOutcomeError("complete_body_too_large")
