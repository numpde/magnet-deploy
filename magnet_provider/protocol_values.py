"""Centralize pinned API constraints reused by provider protocol consumers.

Contract tests bind these validators and limits to the pinned upstream schemas;
operation modules retain their own error vocabularies.
"""

from __future__ import annotations

from datetime import datetime
import re


_SHA256_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
MAX_JOB_FEED_PAGE_ITEMS = 100


def render_api_utc_timestamp(value: datetime) -> str:
    """Render a validated API receipt timestamp for operator evidence."""

    return value.isoformat().replace("+00:00", "Z")


def is_sha256_fingerprint(value: object) -> bool:
    """Return whether a value is the shared lowercase SHA-256 wire form."""

    return (
        type(value) is str
        and _SHA256_FINGERPRINT.fullmatch(value) is not None
    )
