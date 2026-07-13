"""Exact command and response values for Server A attempt start."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
import re

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.resource_ref import is_bounded_resource_ref


ATTEMPT_START_REQUEST_SCHEMA_ID = "nmr.provider.execution_attempt_start_request.v1"
ATTEMPT_START_RESPONSE_SCHEMA_ID = "nmr.provider.execution_attempt_start_response.v1"
# Bound to the generated pinned route fact by test_protocol_projection.py.
MAX_ATTEMPT_START_BODY_BYTES = 4_096
# This is a provider-owned defensive response bound, not a Server A route limit:
# fixed envelope + two 1,024-byte refs + 1,024 accepted analysis-kind bytes,
# allowing every analysis-kind byte to require one additional JSON escape byte.
MAX_ATTEMPT_START_RESPONSE_BYTES = 4_412
MAX_ANALYSIS_KIND_REF_BYTES = 1_024

_ATTEMPT_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_EXECUTION_ATTEMPT_REF = re.compile(
    r"execution_attempt:sha256:[0-9a-f]{64}",
    re.ASCII,
)
_SERVER_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?Z",
    re.ASCII,
)
_RESPONSE_FIELDS = {
    "analysis_kind_ref",
    "execution_attempt_ref",
    "job_ref",
    "provider_ref",
    "replayed",
    "schema_id",
    "started_at",
    "state",
}


class AttemptStartError(ValueError):
    """A local command or untrusted start response violates its contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt start rejected: {reason}")


class InvalidStartResponse(AttemptStartError):
    """An untrusted start response is not structurally safe evidence."""


class StartDisposition(Enum):
    FRESH_IN_PROGRESS = "fresh_in_progress"
    REPLAYED_IN_PROGRESS = "replayed_in_progress"
    REPLAYED_SUCCEEDED = "replayed_succeeded"
    REPLAYED_FAILED = "replayed_failed"


@dataclass(frozen=True, slots=True)
class PreparedAttemptStart:
    job_ref: str
    provider_ref: str
    provider_attempt_key: str
    canonical_body: bytes

    def __post_init__(self) -> None:
        _snapshot_prepared(self)


@dataclass(frozen=True, slots=True)
class ValidatedStartResponse:
    execution_attempt_ref: str
    job_ref: str
    analysis_kind_ref: str
    provider_ref: str
    state: str
    started_at: datetime
    replayed: bool

    def __post_init__(self) -> None:
        _snapshot_response(self)


@dataclass(frozen=True, slots=True)
class AttemptStartReceipt:
    provider_attempt_key: str
    execution_attempt_ref: str
    started_at: datetime
    disposition: StartDisposition

    def __post_init__(self) -> None:
        _require_attempt_key(self.provider_attempt_key)
        _require_execution_attempt_ref(self.execution_attempt_ref)
        _require_utc_datetime(self.started_at)
        if type(self.disposition) is not StartDisposition:
            raise AttemptStartError("disposition_type")


class StartResponseDrift(AttemptStartError):
    """A structurally safe response contradicts retained start authority."""

    def __init__(self, reason: str, *, response: ValidatedStartResponse) -> None:
        _snapshot_response(response)
        self.response = response
        super().__init__(reason)


def prepare_attempt_start(
    *,
    job_ref: str,
    provider_ref: str,
    provider_attempt_key: str,
) -> PreparedAttemptStart:
    """Prepare the sole canonical body that every retry must reuse."""

    _require_resource_ref("job_ref", job_ref)
    _require_resource_ref("provider_ref", provider_ref)
    _require_attempt_key(provider_attempt_key)
    body = _render_body(
        job_ref=job_ref,
        provider_ref=provider_ref,
        provider_attempt_key=provider_attempt_key,
    )
    if len(body) > MAX_ATTEMPT_START_BODY_BYTES:
        raise AttemptStartError("body_too_large")
    return PreparedAttemptStart(
        job_ref=job_ref,
        provider_ref=provider_ref,
        provider_attempt_key=provider_attempt_key,
        canonical_body=body,
    )


def parse_attempt_start_response(
    response_bytes: bytes,
    *,
    command: PreparedAttemptStart,
    expected_analysis_kind_ref: str,
) -> AttemptStartReceipt:
    """Return a bound receipt or bounded structural evidence of protocol drift."""

    snapshot = _snapshot_prepared(command)
    _require_analysis_kind_ref(expected_analysis_kind_ref)
    if type(response_bytes) is not bytes:
        raise InvalidStartResponse("response_type")
    if len(response_bytes) > MAX_ATTEMPT_START_RESPONSE_BYTES:
        raise InvalidStartResponse("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise InvalidStartResponse("invalid_response_json") from None
    if type(document) is not dict or set(document) != _RESPONSE_FIELDS:
        raise InvalidStartResponse("invalid_response_shape")
    if document["schema_id"] != ATTEMPT_START_RESPONSE_SCHEMA_ID:
        raise InvalidStartResponse("wrong_response_schema_id")

    try:
        response = ValidatedStartResponse(
            execution_attempt_ref=document["execution_attempt_ref"],
            job_ref=document["job_ref"],
            analysis_kind_ref=document["analysis_kind_ref"],
            provider_ref=document["provider_ref"],
            state=document["state"],
            started_at=_parse_server_timestamp(document["started_at"]),
            replayed=document["replayed"],
        )
    except AttemptStartError as exc:
        raise InvalidStartResponse(exc.reason) from None
    if response.job_ref != snapshot[0]:
        raise StartResponseDrift("job_ref_mismatch", response=response)
    if response.provider_ref != snapshot[1]:
        raise StartResponseDrift("provider_ref_mismatch", response=response)
    if response.analysis_kind_ref != expected_analysis_kind_ref:
        raise StartResponseDrift("analysis_kind_ref_mismatch", response=response)
    if not response.replayed and response.state != "in_progress":
        raise StartResponseDrift("fresh_terminal_state", response=response)

    if not response.replayed:
        disposition = StartDisposition.FRESH_IN_PROGRESS
    elif response.state == "in_progress":
        disposition = StartDisposition.REPLAYED_IN_PROGRESS
    elif response.state == "succeeded":
        disposition = StartDisposition.REPLAYED_SUCCEEDED
    else:
        disposition = StartDisposition.REPLAYED_FAILED
    return AttemptStartReceipt(
        provider_attempt_key=snapshot[2],
        execution_attempt_ref=response.execution_attempt_ref,
        started_at=response.started_at,
        disposition=disposition,
    )


def _snapshot_prepared(value: object) -> tuple[str, str, str, bytes]:
    if type(value) is not PreparedAttemptStart:
        raise AttemptStartError("command_type")
    _require_resource_ref("job_ref", value.job_ref)
    _require_resource_ref("provider_ref", value.provider_ref)
    _require_attempt_key(value.provider_attempt_key)
    if type(value.canonical_body) is not bytes:
        raise AttemptStartError("canonical_body_type")
    expected = _render_body(
        job_ref=value.job_ref,
        provider_ref=value.provider_ref,
        provider_attempt_key=value.provider_attempt_key,
    )
    if value.canonical_body != expected:
        raise AttemptStartError("canonical_body_mismatch")
    if len(value.canonical_body) > MAX_ATTEMPT_START_BODY_BYTES:
        raise AttemptStartError("body_too_large")
    return (
        value.job_ref,
        value.provider_ref,
        value.provider_attempt_key,
        value.canonical_body,
    )


def _snapshot_response(value: object) -> tuple[object, ...]:
    if type(value) is not ValidatedStartResponse:
        raise AttemptStartError("validated_response_type")
    _require_execution_attempt_ref(value.execution_attempt_ref)
    _require_resource_ref("job_ref", value.job_ref)
    _require_analysis_kind_ref(value.analysis_kind_ref)
    _require_resource_ref("provider_ref", value.provider_ref)
    if type(value.state) is not str or value.state not in {
        "in_progress",
        "succeeded",
        "failed",
    }:
        raise AttemptStartError("invalid_state")
    _require_utc_datetime(value.started_at)
    if type(value.replayed) is not bool:
        raise AttemptStartError("replayed_type")
    return (
        value.execution_attempt_ref,
        value.job_ref,
        value.analysis_kind_ref,
        value.provider_ref,
        value.state,
        value.started_at,
        value.replayed,
    )


def _render_body(*, job_ref: str, provider_ref: str, provider_attempt_key: str) -> bytes:
    return canonical_json_bytes(
        {
            "job_ref": job_ref,
            "provider_attempt_key": provider_attempt_key,
            "provider_ref": provider_ref,
            "schema_id": ATTEMPT_START_REQUEST_SCHEMA_ID,
        }
    )


def _require_resource_ref(name: str, value: object) -> None:
    if not is_bounded_resource_ref(value):
        raise AttemptStartError(f"invalid_{name}")


def _require_attempt_key(value: object) -> None:
    if type(value) is not str or _ATTEMPT_KEY.fullmatch(value) is None:
        raise AttemptStartError("invalid_provider_attempt_key")


def _require_execution_attempt_ref(value: object) -> None:
    if type(value) is not str or _EXECUTION_ATTEMPT_REF.fullmatch(value) is None:
        raise AttemptStartError("invalid_execution_attempt_ref")


def _require_analysis_kind_ref(value: object) -> None:
    if type(value) is not str:
        raise AttemptStartError("invalid_analysis_kind_ref")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        encoded = b""
    if (
        not encoded
        or len(encoded) > MAX_ANALYSIS_KIND_REF_BYTES
        or value != value.strip()
        or not value.isprintable()
    ):
        raise AttemptStartError("invalid_analysis_kind_ref")


def _parse_server_timestamp(value: object) -> datetime:
    if type(value) is not str or _SERVER_UTC_TIMESTAMP.fullmatch(value) is None:
        raise AttemptStartError("invalid_started_at")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise AttemptStartError("invalid_started_at") from None
    _require_utc_datetime(parsed)
    return parsed


def _require_utc_datetime(value: object) -> None:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise AttemptStartError("invalid_started_at")
