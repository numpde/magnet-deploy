"""Define provider-owned process and capability-lane policy."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class ProviderSharedPolicy:
    server_a_origin: str
    server_a_http_io_timeout_seconds: float
    server_a_tls_ca_certificate_path: Path | None
    shutdown_drain_timeout_seconds: float


@dataclass(frozen=True, slots=True)
class CapabilityLanePolicy:
    generation_id: str
    not_before: datetime
    not_after: datetime | None
    feed_page_size: int
    feed_maximum_pages: int
    operational_poll_interval_seconds: float
    maximum_cancellation_observation_gap_seconds: float
    analysis_unavailable_initial_retry_interval_seconds: float
    analysis_unavailable_maximum_retry_interval_seconds: float
