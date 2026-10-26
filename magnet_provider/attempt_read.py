"""Validate one provider API snapshot against retained Job and Attempt identities."""

from __future__ import annotations

from dataclasses import dataclass

from provider_core.attempt_response import require_attempt_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.protocol_values import is_execution_attempt_state
from magnet_provider.resource_ref import is_job_ref


ATTEMPT_READ_RESPONSE_SCHEMA_ID = (
    "nmr.provider.execution_attempt_read_response.v1"
)
MAX_ATTEMPT_READ_RESPONSE_BYTES = 65_536

_JOB_STATES = frozenset({"open", "closed", "cancelled"})
_RESPONSE_FIELDS = {
    "execution_attempt_ref",
    "job_ref",
    "job_state",
    "schema_id",
    "state",
}


class AttemptReadError(ValueError):
    """An untrusted attempt snapshot violates the local read contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt snapshot rejected: {reason}")


class InvalidAttemptReadResponse(AttemptReadError):
    """The response cannot serve as bounded lifecycle evidence."""


class AttemptReadResponseDrift(AttemptReadError):
    """A validated response names a different retained Job or Attempt identity."""


@dataclass(frozen=True, slots=True)
class AttemptSnapshot:
    """Point-in-time states; Job lifecycle does not rewrite Attempt state."""

    execution_attempt_ref: str
    job_ref: str
    attempt_state: str
    job_state: str

    def __post_init__(self) -> None:
        try:
            require_attempt_ref(self.execution_attempt_ref)
        except ValueError:
            raise InvalidAttemptReadResponse("invalid_execution_attempt_ref") from None
        if not is_job_ref(self.job_ref):
            raise InvalidAttemptReadResponse("invalid_job_ref")
        if not is_execution_attempt_state(self.attempt_state):
            raise InvalidAttemptReadResponse("invalid_attempt_state")
        if type(self.job_state) is not str or self.job_state not in _JOB_STATES:
            raise InvalidAttemptReadResponse("invalid_job_state")


def parse_attempt_read_response(
    response_bytes: bytes,
    *,
    expected_execution_attempt_ref: str,
    expected_job_ref: str,
) -> AttemptSnapshot:
    """Return bounded lifecycle facts only after identity binding succeeds."""

    try:
        require_attempt_ref(expected_execution_attempt_ref)
    except ValueError:
        raise AttemptReadError("invalid_expected_execution_attempt_ref") from None
    if not is_job_ref(expected_job_ref):
        raise AttemptReadError("invalid_expected_job_ref")
    if type(response_bytes) is not bytes:
        raise InvalidAttemptReadResponse("response_type")
    if len(response_bytes) > MAX_ATTEMPT_READ_RESPONSE_BYTES:
        raise InvalidAttemptReadResponse("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise InvalidAttemptReadResponse("invalid_response_json") from None
    if type(document) is not dict or set(document) != _RESPONSE_FIELDS:
        raise InvalidAttemptReadResponse("invalid_response_shape")
    if document["schema_id"] != ATTEMPT_READ_RESPONSE_SCHEMA_ID:
        raise InvalidAttemptReadResponse("wrong_response_schema_id")

    execution_attempt_ref = document["execution_attempt_ref"]
    job_ref = document["job_ref"]
    attempt_state = document["state"]
    job_state = document["job_state"]
    snapshot = AttemptSnapshot(
        execution_attempt_ref=execution_attempt_ref,
        job_ref=job_ref,
        attempt_state=attempt_state,
        job_state=job_state,
    )
    if execution_attempt_ref != expected_execution_attempt_ref:
        raise AttemptReadResponseDrift("execution_attempt_ref_mismatch")
    if job_ref != expected_job_ref:
        raise AttemptReadResponseDrift("job_ref_mismatch")
    return snapshot
