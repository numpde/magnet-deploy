"""Own analysis-implementation-neutral progress commands bound to the provider API."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Protocol, TypeGuard

from provider_core.attempt_response import require_attempt_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.protocol_values import parse_api_utc_timestamp


ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_progress_request.v1"
)
ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID = (
    "nmr.provider.execution_attempt_progress_response.v1"
)
MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES = 65_536

_RESPONSE_FIELDS = {
    "condition_code",
    "execution_attempt_ref",
    "phase",
    "schema_id",
    "updated_at",
}
_CONDITION_CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
_MAX_CONDITION_CODE_CHARACTERS = 128


def is_attempt_progress_condition_code(value: object) -> TypeGuard[str]:
    """Return whether a non-null value satisfies the exact wire contract."""

    return (
        type(value) is str
        and 1 <= len(value) <= _MAX_CONDITION_CODE_CHARACTERS
        and _CONDITION_CODE.fullmatch(value) is not None
    )


class AttemptProgressError(ValueError):
    """A local command or untrusted progress receipt violates its contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt progress rejected: {reason}")


class InvalidProgressResponse(AttemptProgressError):
    """An untrusted response cannot serve as bounded progress evidence."""


class AttemptProgressPhase(Enum):
    """Coarse observations; ``running`` means analysis invocation is imminent.

    It does not prove that execution began.
    """

    PREPARING = "preparing"
    RUNNING = "running"


class AttemptProgressReporter(Protocol):
    """Observe progress separately from immutable input and terminal outcome."""

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        """Observe one defined phase without acquiring outcome ownership."""

        ...

    async def report_condition(self, condition_code: str | None, /) -> None:
        """Observe or clear one condition without acquiring outcome ownership."""

        ...


@dataclass(frozen=True, slots=True)
class PreparedAttemptProgress:
    """Retain one validated request target and body for response binding."""

    execution_attempt_ref: str
    phase: AttemptProgressPhase
    condition_code: str | None
    canonical_body: bytes

    def __post_init__(self) -> None:
        _validate_command(self)


class ProgressResponseDrift(AttemptProgressError):
    """A validated response contradicts the retained command."""


def prepare_attempt_progress(
    *,
    execution_attempt_ref: str,
    phase: AttemptProgressPhase,
    condition_code: str | None,
) -> PreparedAttemptProgress:
    """Prepare one exact request or reject invalid local snapshot facts."""

    body = _render_body(phase, condition_code)
    return PreparedAttemptProgress(
        execution_attempt_ref,
        phase,
        condition_code,
        body,
    )


def parse_attempt_progress_response(
    response_bytes: bytes,
    *,
    command: PreparedAttemptProgress,
) -> datetime:
    """Validate the projected receipt and bind it to the retained command.

    The controller retains the server timestamp only as operator evidence. It
    does not become a second local progress state or influence later snapshots.
    """

    if type(command) is not PreparedAttemptProgress:
        raise AttemptProgressError("command_type")
    if type(response_bytes) is not bytes:
        raise InvalidProgressResponse("response_type")
    if len(response_bytes) > MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES:
        raise InvalidProgressResponse("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise InvalidProgressResponse("invalid_response_json") from None
    if type(document) is not dict or set(document) != _RESPONSE_FIELDS:
        raise InvalidProgressResponse("invalid_response_shape")
    if document["schema_id"] != ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID:
        raise InvalidProgressResponse("wrong_response_schema_id")
    try:
        execution_attempt_ref = _require_execution_attempt_ref(
            document["execution_attempt_ref"]
        )
        phase = _parse_phase(document["phase"])
        condition_code = _require_condition_code(document["condition_code"])
        updated_at = parse_api_utc_timestamp(document["updated_at"])
        if updated_at is None:
            raise AttemptProgressError("invalid_updated_at")
    except AttemptProgressError as exc:
        raise InvalidProgressResponse(exc.reason) from None
    if execution_attempt_ref != command.execution_attempt_ref:
        raise ProgressResponseDrift("execution_attempt_ref_mismatch")
    if phase is not command.phase:
        raise ProgressResponseDrift("phase_mismatch")
    if condition_code != command.condition_code:
        raise ProgressResponseDrift("condition_code_mismatch")
    return updated_at


def _render_body(
    phase: AttemptProgressPhase,
    condition_code: str | None,
) -> bytes:
    _require_phase(phase)
    _require_condition_code(condition_code)
    return canonical_json_bytes(
        {
            "condition_code": condition_code,
            "phase": phase.value,
            "schema_id": ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
        }
    )


def _validate_command(value: PreparedAttemptProgress) -> None:
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_phase(value.phase)
    _require_condition_code(value.condition_code)
    if type(value.canonical_body) is not bytes:
        raise AttemptProgressError("canonical_body_type")
    if value.canonical_body != _render_body(value.phase, value.condition_code):
        raise AttemptProgressError("canonical_body_mismatch")


def _parse_phase(value: object) -> AttemptProgressPhase:
    if type(value) is not str:
        raise AttemptProgressError("invalid_phase")
    try:
        return AttemptProgressPhase(value)
    except ValueError:
        raise AttemptProgressError("invalid_phase") from None


def _require_phase(value: object) -> None:
    if type(value) is not AttemptProgressPhase:
        raise AttemptProgressError("invalid_phase")


def _require_condition_code(value: object) -> str | None:
    if value is None:
        return None
    if not is_attempt_progress_condition_code(value):
        raise AttemptProgressError("invalid_condition_code")
    return value


def _require_execution_attempt_ref(value: object) -> str:
    try:
        require_attempt_ref(value)
    except ValueError:
        raise AttemptProgressError("invalid_execution_attempt_ref") from None
    return value
