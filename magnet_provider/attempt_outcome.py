"""Validate producer outcome fields and scientific result limits."""

from __future__ import annotations

import re

from magnet_provider.failure_message import (
    MAX_FAILURE_MESSAGE_CHARS,
    is_failure_message,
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
    """A producer outcome field violates its contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt outcome rejected: {reason}")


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
