"""Compose one capability's static process-lane inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeAlias

from magnet_provider.analysis_implementation import BoundAnalysisImplementation
from magnet_provider.analysis_implementation_definition import (
    AnalysisImplementationPreparer,
    AnalysisImplementationDefinition,
)
from magnet_provider.provider_http import ProviderHttpClient
from magnet_provider.provider_policy import CapabilityLanePolicy
from magnet_provider.terminal_intent import TerminalIntentRecoveryStore


CapabilityLanePace: TypeAlias = Callable[
    [asyncio.Event | None, float], Awaitable[bool]
]


class CapabilityStatusBoard(Protocol):
    stop_event: asyncio.Event

    def set_runner_ready(self, capability_key: str, ready: bool, /) -> None: ...

    def set_feed_available(self, capability_key: str, available: bool, /) -> None: ...

    def set_attempt_observation_available(
        self, capability_key: str, available: bool, /
    ) -> None: ...

    def set_analysis_available(
        self, capability_key: str, available: bool, /
    ) -> None: ...

    def set_terminal_redelivery(
        self, capability_key: str, active: bool, /
    ) -> None: ...

    def revalidate_runner_after_terminal(self, capability_key: str, /) -> None: ...

    def set_hold(self, capability_key: str, status: str, /) -> None: ...

    def publish_fatal(self) -> None: ...

    def publish_stopping(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ProductAnalysisImplementation:
    """Pair one implementation definition with product-owned preparation."""

    definition: AnalysisImplementationDefinition
    prepare: AnalysisImplementationPreparer


@dataclass(frozen=True, slots=True)
class CapabilityLaneSpec:
    """Bind one product implementation to its decoded generic lane policy."""

    implementation: ProductAnalysisImplementation
    policy: CapabilityLanePolicy


@dataclass(frozen=True, slots=True)
class CapabilityLaneContext:
    """Retain borrowed process ports without acquiring their lifecycle."""

    spec: CapabilityLaneSpec
    capability: BoundAnalysisImplementation
    provider_client: ProviderHttpClient
    terminal_intents: TerminalIntentRecoveryStore
    status_board: CapabilityStatusBoard
    pace: CapabilityLanePace

    @property
    def stop_event(self) -> asyncio.Event:
        return self.status_board.stop_event
