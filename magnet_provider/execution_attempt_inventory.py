"""Validate the provider API's bounded in-progress Attempt inventory."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import re
from typing import cast, Protocol

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_identity import is_bounded_provider_attempt_key
from magnet_provider.attempt_start import is_execution_attempt_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.protocol_values import parse_api_utc_timestamp
from magnet_provider.resource_ref import is_job_ref


EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID = (
    "nmr.provider.execution_attempts.list.response.v1"
)
MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS = 100
MAX_EXECUTION_ATTEMPT_INVENTORY_QUERY_BYTES = 2_048
MAX_EXECUTION_ATTEMPT_INVENTORY_RESPONSE_BYTES = 65_536

_CURSOR = re.compile(
    r"(?:[A-Za-z0-9_-]{4})*"
    r"(?:[A-Za-z0-9_-][AQgw]|"
    r"[A-Za-z0-9_-]{2}[AEIMQUYcgkosw048]|"
    r"[A-Za-z0-9_-]{4})",
    re.ASCII,
)
_PAGE_FIELDS = {"attempts", "next_cursor", "schema_id"}
_ITEM_FIELDS = {
    "analysis_kind_ref",
    "execution_attempt_ref",
    "job_ref",
    "provider_attempt_key",
    "started_at",
    "state",
}


class ExecutionAttemptInventoryError(ValueError):
    """A query or untrusted inventory page violates its exact contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"execution Attempt inventory rejected: {reason}")


@dataclass(frozen=True, slots=True, kw_only=True)
class InProgressExecutionAttempt:
    analysis_kind_ref: str
    execution_attempt_ref: str
    job_ref: str
    provider_attempt_key: str
    started_at: datetime

    def __post_init__(self) -> None:
        if not is_analysis_kind_ref(self.analysis_kind_ref):
            raise ExecutionAttemptInventoryError("analysis_kind_ref")
        if not is_execution_attempt_ref(self.execution_attempt_ref):
            raise ExecutionAttemptInventoryError("execution_attempt_ref")
        if not is_job_ref(self.job_ref):
            raise ExecutionAttemptInventoryError("job_ref")
        if not is_bounded_provider_attempt_key(self.provider_attempt_key):
            raise ExecutionAttemptInventoryError("provider_attempt_key")
        if type(self.started_at) is not datetime or self.started_at.tzinfo is not UTC:
            raise ExecutionAttemptInventoryError("started_at")


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutionAttemptInventoryPage:
    attempts: tuple[InProgressExecutionAttempt, ...]
    next_cursor: str | None

    def __post_init__(self) -> None:
        if type(self.attempts) is not tuple or any(
            type(item) is not InProgressExecutionAttempt for item in self.attempts
        ):
            raise ExecutionAttemptInventoryError("attempts_type")
        if len(self.attempts) > MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS:
            raise ExecutionAttemptInventoryError("too_many_attempts")
        if len({item.execution_attempt_ref for item in self.attempts}) != len(
            self.attempts
        ):
            raise ExecutionAttemptInventoryError("duplicate_execution_attempt_ref")
        if not _attempts_follow_inventory_order(self.attempts):
            raise ExecutionAttemptInventoryError("invalid_attempt_order")
        _require_optional_cursor(self.next_cursor)
        if not self.attempts and self.next_cursor is not None:
            raise ExecutionAttemptInventoryError("empty_page_with_cursor")


@dataclass(frozen=True, slots=True)
class ExecutionAttemptInventoryUnavailable:
    """The read-only inventory could not produce an authoritative page."""


class ProviderExecutionAttemptInventoryClient(Protocol):
    async def read_execution_attempt_inventory_page(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> (
        ExecutionAttemptInventoryPage
        | ExecutionAttemptInventoryUnavailable
        | _provider_protocol.ProviderProtocolFailure
    ): ...


def require_provider_execution_attempt_inventory_client(
    value: object,
    /,
) -> ProviderExecutionAttemptInventoryClient:
    if not callable(getattr(value, "read_execution_attempt_inventory_page", None)):
        raise TypeError("provider execution-Attempt inventory client port is invalid")
    return cast(ProviderExecutionAttemptInventoryClient, value)


def render_execution_attempt_inventory_query(
    *,
    limit: int,
    cursor: str | None = None,
) -> bytes:
    """Render the sole signed query spelling used for inventory delivery."""

    _require_limit(limit)
    _require_optional_cursor(cursor)
    fields = [("state", "in_progress"), ("limit", str(limit))]
    if cursor is not None:
        fields.append(("cursor", cursor))
    query = "&".join(f"{name}={value}" for name, value in fields).encode("ascii")
    if len(query) > MAX_EXECUTION_ATTEMPT_INVENTORY_QUERY_BYTES:
        raise ExecutionAttemptInventoryError("query_too_large")
    return query


def parse_execution_attempt_inventory_page(
    response_bytes: bytes,
    /,
    *,
    limit: int,
) -> ExecutionAttemptInventoryPage:
    """Parse one complete canonical inventory page before policy sees it."""

    _require_limit(limit)
    if type(response_bytes) is not bytes:
        raise ExecutionAttemptInventoryError("response_type")
    if len(response_bytes) > MAX_EXECUTION_ATTEMPT_INVENTORY_RESPONSE_BYTES:
        raise ExecutionAttemptInventoryError("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise ExecutionAttemptInventoryError("invalid_response_json") from None
    if type(document) is not dict or set(document) != _PAGE_FIELDS:
        raise ExecutionAttemptInventoryError("invalid_response_shape")
    if document["schema_id"] != EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID:
        raise ExecutionAttemptInventoryError("wrong_response_schema_id")
    raw_attempts = document["attempts"]
    if type(raw_attempts) is not list:
        raise ExecutionAttemptInventoryError("invalid_attempts")
    if (
        len(raw_attempts) > limit
        or len(raw_attempts) > MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS
    ):
        raise ExecutionAttemptInventoryError("too_many_attempts")
    attempts = tuple(_parse_attempt(item) for item in raw_attempts)
    next_cursor = document["next_cursor"]
    _require_optional_cursor(next_cursor)
    if next_cursor is not None:
        if not attempts:
            raise ExecutionAttemptInventoryError("empty_page_with_cursor")
        if len(attempts) != limit:
            raise ExecutionAttemptInventoryError("partial_page_with_cursor")
        render_execution_attempt_inventory_query(limit=limit, cursor=next_cursor)
    return ExecutionAttemptInventoryPage(
        attempts=attempts,
        next_cursor=next_cursor,
    )


def _parse_attempt(value: object) -> InProgressExecutionAttempt:
    if type(value) is not dict or set(value) != _ITEM_FIELDS:
        raise ExecutionAttemptInventoryError("invalid_attempt_shape")
    if value["state"] != "in_progress":
        raise ExecutionAttemptInventoryError("invalid_attempt_state")
    started_at = parse_api_utc_timestamp(value["started_at"])
    if started_at is None:
        raise ExecutionAttemptInventoryError("started_at")
    return InProgressExecutionAttempt(
        analysis_kind_ref=value["analysis_kind_ref"],
        execution_attempt_ref=value["execution_attempt_ref"],
        job_ref=value["job_ref"],
        provider_attempt_key=value["provider_attempt_key"],
        started_at=started_at,
    )


def _attempts_follow_inventory_order(
    attempts: tuple[InProgressExecutionAttempt, ...],
) -> bool:
    return all(
        previous.started_at > current.started_at
        or (
            previous.started_at == current.started_at
            and previous.execution_attempt_ref < current.execution_attempt_ref
        )
        for previous, current in zip(attempts, attempts[1:], strict=False)
    )


def _require_limit(value: object) -> None:
    if (
        type(value) is not int
        or value < 1
        or value > MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS
    ):
        raise ExecutionAttemptInventoryError("invalid_limit")


def _require_optional_cursor(value: object) -> None:
    if value is None:
        return
    if type(value) is not str or not value or _CURSOR.fullmatch(value) is None:
        raise ExecutionAttemptInventoryError("invalid_cursor")
