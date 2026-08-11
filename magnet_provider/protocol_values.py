"""Centralize pinned API constraints reused by provider protocol consumers.

Contract tests bind these validators and limits to the pinned upstream schemas;
operation modules retain their own error vocabularies.
"""

from __future__ import annotations

from datetime import UTC, datetime
import re


_API_UTC_TIMESTAMP = re.compile(
    r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.(?!000000)[0-9]{6})?Z",
    re.ASCII,
)
_SHA256_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_EXECUTION_ATTEMPT_STATES = frozenset(
    {"in_progress", "succeeded", "failed", "expired"}
)

MAX_JOB_FEED_PAGE_ITEMS = 100


def parse_api_utc_timestamp(value: object) -> datetime | None:
    """Return one exact API timestamp, leaving operation errors to callers."""

    if type(value) is not str or _API_UTC_TIMESTAMP.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return None
    return parsed if parsed.tzinfo is UTC else None


def render_api_utc_timestamp(value: datetime) -> str:
    """Render a validated API receipt timestamp for operator evidence."""

    return value.isoformat().replace("+00:00", "Z")


def is_sha256_fingerprint(value: object) -> bool:
    """Return whether a value is the shared lowercase SHA-256 wire form."""

    return (
        type(value) is str
        and _SHA256_FINGERPRINT.fullmatch(value) is not None
    )


def is_execution_attempt_state(value: object) -> bool:
    """Return whether a value is one published execution-attempt state."""

    return type(value) is str and value in _EXECUTION_ATTEMPT_STATES
