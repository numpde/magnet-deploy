"""Define provider-owned process and analysis-lane policy."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.api import require_api_topology
from provider_core.transport import require_unix_socket_path

from magnet_provider.protocol_values import MAX_JOB_FEED_PAGE_ITEMS
from magnet_provider.run_generation import CreatedAtWindow, require_generation_id


@dataclass(frozen=True, slots=True)
class ProviderDeliveryPolicy:
    endpoint: DeliveryEndpoint
    exchange_seconds: float
    retirement_seconds: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "exchange_seconds", _positive_seconds(self.exchange_seconds, "delivery.exchange_seconds"))
        object.__setattr__(self, "retirement_seconds", _positive_seconds(self.retirement_seconds, "delivery.retirement_seconds"))


@dataclass(frozen=True, slots=True)
class ProviderSharedPolicy:
    """Retain process-wide transport, drain, and presentation policy."""

    server_a_origin: str
    server_a_proxy_socket: str
    server_a_http_io_timeout_seconds: float
    server_a_retirement_seconds: float
    server_a_topology: str
    server_a_tls_ca_certificate_path: Path | None
    shutdown_drain_timeout_seconds: float
    hello_display_name: str
    hello_description: str
    hello_publication_interval_seconds: float
    delivery: ProviderDeliveryPolicy

    def __post_init__(self) -> None:
        _require_text(self.server_a_origin, "server_a_origin")
        require_unix_socket_path(self.server_a_proxy_socket)
        require_api_topology(self.server_a_topology)
        _require_optional_absolute_path(self.server_a_tls_ca_certificate_path)
        http_timeout = _positive_seconds(
            self.server_a_http_io_timeout_seconds,
            "server_a_http_io_timeout_seconds",
        )
        drain_timeout = _positive_seconds(
            self.shutdown_drain_timeout_seconds,
            "shutdown_drain_timeout_seconds",
        )
        hello_interval = _positive_seconds(
            self.hello_publication_interval_seconds,
            "hello_publication_interval_seconds",
        )
        object.__setattr__(self, "server_a_http_io_timeout_seconds", http_timeout)
        object.__setattr__(self, "server_a_retirement_seconds", _positive_seconds(
            self.server_a_retirement_seconds, "server_a_retirement_seconds",
        ))
        object.__setattr__(self, "shutdown_drain_timeout_seconds", drain_timeout)
        object.__setattr__(
            self, "hello_publication_interval_seconds", hello_interval
        )


@dataclass(frozen=True, slots=True)
class AnalysisLanePolicy:
    """Retain intrinsically valid admission and retry policy for one lane."""

    generation_id: str
    generation_scope: CreatedAtWindow
    feed_page_size: int
    feed_maximum_pages: int
    operational_poll_interval_seconds: float
    maximum_cancellation_observation_gap_seconds: float
    analysis_unavailable_initial_retry_interval_seconds: float
    analysis_unavailable_maximum_retry_interval_seconds: float

    def __post_init__(self) -> None:
        require_generation_id(self.generation_id)
        if type(self.generation_scope) is not CreatedAtWindow:
            raise TypeError("generation_scope must be an exact CreatedAtWindow")
        _require_feed_bounds(
            page_size=self.feed_page_size,
            maximum_pages=self.feed_maximum_pages,
        )
        poll = _positive_seconds(
            self.operational_poll_interval_seconds,
            "operational_poll_interval_seconds",
        )
        gap = _positive_seconds(
            self.maximum_cancellation_observation_gap_seconds,
            "maximum_cancellation_observation_gap_seconds",
        )
        initial = _positive_seconds(
            self.analysis_unavailable_initial_retry_interval_seconds,
            "analysis_unavailable_initial_retry_interval_seconds",
        )
        maximum = _positive_seconds(
            self.analysis_unavailable_maximum_retry_interval_seconds,
            "analysis_unavailable_maximum_retry_interval_seconds",
        )
        if maximum < initial:
            raise ValueError(
                "analysis retry maximum must not be below its initial value"
            )
        object.__setattr__(self, "operational_poll_interval_seconds", poll)
        object.__setattr__(
            self, "maximum_cancellation_observation_gap_seconds", gap
        )
        object.__setattr__(
            self, "analysis_unavailable_initial_retry_interval_seconds", initial
        )
        object.__setattr__(
            self, "analysis_unavailable_maximum_retry_interval_seconds", maximum
        )


def require_shutdown_drain_limit(
    shared: ProviderSharedPolicy,
    maximum_shutdown_drain_seconds: float,
) -> None:
    """Keep persisted drain policy within the deployment-owned ceiling."""

    maximum = _positive_seconds(
        maximum_shutdown_drain_seconds,
        "maximum_shutdown_drain_seconds",
    )
    if shared.shutdown_drain_timeout_seconds > maximum:
        raise ValueError(
            "provider configuration shutdown drain exceeds its deployment maximum"
        )


def _require_text(value: object, name: str) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if not value or value != value.strip():
        raise ValueError(f"{name} must be non-empty trimmed text")


def _require_optional_absolute_path(value: object) -> None:
    if value is None:
        return
    if not isinstance(value, Path):
        raise TypeError("server_a_tls_ca_certificate_path must be a Path")
    if not value.is_absolute():
        raise ValueError("server_a_tls_ca_certificate_path must be absolute")


def _positive_seconds(value: object, name: str) -> float:
    if type(value) not in (int, float):
        raise TypeError(f"{name} must be an exact int or float")
    try:
        valid = math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def _require_feed_bounds(*, page_size: object, maximum_pages: object) -> None:
    if type(page_size) is not int:
        raise TypeError("feed_page_size must be an exact int")
    if not 0 < page_size <= MAX_JOB_FEED_PAGE_ITEMS:
        raise ValueError("feed_page_size must fit the provider feed contract")
    if type(maximum_pages) is not int:
        raise TypeError("feed_maximum_pages must be an exact int")
    if maximum_pages < 1:
        raise ValueError("feed_maximum_pages must be positive")
