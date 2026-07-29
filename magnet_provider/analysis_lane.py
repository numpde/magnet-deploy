"""Compose one analysis implementation's process-lane inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeAlias

from magnet_provider.analysis_implementation import BoundAnalysisImplementation
from magnet_provider.analysis_implementation_definition import (
    ProductAnalysisImplementation,
)
from magnet_provider.provider_http import ProviderHttpClient
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.terminal_intent import TerminalIntentRecoveryStore


AnalysisLanePace: TypeAlias = Callable[
    [asyncio.Event | None, float], Awaitable[bool]
]


class AnalysisLaneStatusBoard(Protocol):
    stop_event: asyncio.Event

    def set_runner_ready(self, implementation_ref: str, ready: bool, /) -> None: ...

    def set_feed_available(
        self, implementation_ref: str, available: bool, /
    ) -> None: ...

    def set_attempt_observation_available(
        self, implementation_ref: str, available: bool, /
    ) -> None: ...

    def set_analysis_available(
        self, implementation_ref: str, available: bool, /
    ) -> None: ...

    def set_terminal_redelivery(
        self, implementation_ref: str, active: bool, /
    ) -> None: ...

    def revalidate_runner_after_terminal(self, implementation_ref: str, /) -> None: ...

    def set_hold(self, *, implementation_ref: str, status: str) -> None: ...

    def publish_fatal(self) -> None: ...

    def publish_stopping(self) -> None: ...


@dataclass(frozen=True, slots=True)
class AnalysisLaneSpec:
    """Bind one product implementation to its decoded generic lane policy."""

    implementation: ProductAnalysisImplementation
    policy: AnalysisLanePolicy


@dataclass(frozen=True, slots=True)
class AnalysisLaneContext:
    """Retain borrowed process ports without acquiring their lifecycle."""

    policy: AnalysisLanePolicy
    implementation: BoundAnalysisImplementation
    provider_client: ProviderHttpClient
    terminal_intents: TerminalIntentRecoveryStore
    status_board: AnalysisLaneStatusBoard
    pace: AnalysisLanePace
