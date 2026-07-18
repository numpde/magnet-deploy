"""Own capability-neutral progress and its assumed Server A wire contract.

The pinned upstream projection does not yet publish this route or its schemas.
This module temporarily owns the request and receipt vocabulary; replace that
local authority when the projection publishes the progress operation.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
import re
from typing import Protocol

from magnet_provider.attempt_start import is_execution_attempt_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_progress_request.v1"
)
ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID = (
    "nmr.provider.execution_attempt_progress_response.v1"
)
MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES = 65_536

_SERVER_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{6})?Z",
    re.ASCII,
)
_RESPONSE_FIELDS = {
    "execution_attempt_ref",
    "phase",
    "replayed",
    "schema_id",
    "updated_at",
}


class AttemptProgressError(ValueError):
    """A local command or untrusted progress receipt violates its contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt progress rejected: {reason}")


class InvalidProgressResponse(AttemptProgressError):
    """An untrusted progress response is not structurally safe evidence."""


class AttemptProgressPhase(Enum):
    """Coarse phases; ``running`` means invocation, not execution proof."""

    PREPARING = "preparing"
    RUNNING = "running"


class AttemptProgressReporter(Protocol):
    """Observe progress separately from immutable input and terminal outcome."""

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        """Observe one defined phase without acquiring outcome ownership."""

        ...


@dataclass(frozen=True, slots=True)
class PreparedAttemptProgress:
    """Retain one validated request target and body for response binding."""

    execution_attempt_ref: str
    phase: AttemptProgressPhase
    canonical_body: bytes

    def __post_init__(self) -> None:
        _validate_command(self)


class ProgressResponseDrift(AttemptProgressError):
    """A structurally safe response contradicts the retained command."""


def prepare_attempt_progress(
    *,
    execution_attempt_ref: str,
    phase: AttemptProgressPhase,
) -> PreparedAttemptProgress:
    """Prepare one exact request or reject invalid local identity and phase."""

    body = _render_body(phase)
    return PreparedAttemptProgress(execution_attempt_ref, phase, body)


def parse_attempt_progress_response(
    response_bytes: bytes,
    *,
    command: PreparedAttemptProgress,
) -> None:
    """Validate the assumed receipt and bind it to the retained command.

    The controller needs confirmation only. The server timestamp and replay
    flag are checked as receipt evidence but remain Server A-owned facts rather
    than becoming a second local progress state.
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
        _parse_server_timestamp(document["updated_at"])
        if type(document["replayed"]) is not bool:
            raise AttemptProgressError("replayed_type")
    except AttemptProgressError as exc:
        raise InvalidProgressResponse(exc.reason) from None
    if execution_attempt_ref != command.execution_attempt_ref:
        raise ProgressResponseDrift("execution_attempt_ref_mismatch")
    if phase is not command.phase:
        raise ProgressResponseDrift("phase_mismatch")


def _render_body(phase: AttemptProgressPhase) -> bytes:
    _require_phase(phase)
    return canonical_json_bytes(
        {
            "phase": phase.value,
            "schema_id": ATTEMPT_PROGRESS_REQUEST_SCHEMA_ID,
        }
    )


def _validate_command(value: object) -> None:
    if type(value) is not PreparedAttemptProgress:
        raise AttemptProgressError("command_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_phase(value.phase)
    if type(value.canonical_body) is not bytes:
        raise AttemptProgressError("canonical_body_type")
    if value.canonical_body != _render_body(value.phase):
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


def _require_execution_attempt_ref(value: object) -> str:
    if not is_execution_attempt_ref(value):
        raise AttemptProgressError("invalid_execution_attempt_ref")
    return value


def _parse_server_timestamp(value: object) -> datetime:
    if type(value) is not str or _SERVER_UTC_TIMESTAMP.fullmatch(value) is None:
        raise AttemptProgressError("invalid_updated_at")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise AttemptProgressError("invalid_updated_at") from None
    if type(parsed) is not datetime or parsed.tzinfo is not UTC:
        raise AttemptProgressError("invalid_updated_at")
    return parsed
