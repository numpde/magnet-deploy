"""Compose one capability's static process-lane inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeAlias, runtime_checkable

from magnet_provider.analysis_capability import BoundAnalysisCapability
from magnet_provider.capability_definition import (
    CapabilityBindingPreparer,
    CapabilityDefinition,
)
from magnet_provider.provider_http import ProviderHttpClient
from magnet_provider.provider_policy import CapabilityLanePolicy
from magnet_provider.terminal_intent import TerminalIntentRecoveryStore


CapabilityLanePace: TypeAlias = Callable[
    [asyncio.Event | None, float], Awaitable[bool]
]


@runtime_checkable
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
class CapabilityRegistration:
    """Pair one reviewed capability definition with its binding preparation."""

    definition: CapabilityDefinition
    prepare_binding: CapabilityBindingPreparer

    def __post_init__(self) -> None:
        if type(self.definition) is not CapabilityDefinition:
            raise TypeError("definition must be an exact CapabilityDefinition")
        if not callable(self.prepare_binding):
            raise TypeError("prepare_binding must be callable")


@dataclass(frozen=True, slots=True)
class CapabilityLaneSpec:
    """Bind one product registration to its decoded generic lane policy."""

    registration: CapabilityRegistration
    policy: CapabilityLanePolicy

    def __post_init__(self) -> None:
        if type(self.registration) is not CapabilityRegistration:
            raise TypeError("registration must be an exact CapabilityRegistration")
        if type(self.policy) is not CapabilityLanePolicy:
            raise TypeError("policy must be an exact CapabilityLanePolicy")

@dataclass(frozen=True, slots=True)
class CapabilityLaneContext:
    """Retain borrowed process ports without acquiring their lifecycle."""

    spec: CapabilityLaneSpec
    capability: BoundAnalysisCapability
    provider_client: ProviderHttpClient
    terminal_intents: TerminalIntentRecoveryStore
    status_board: CapabilityStatusBoard
    pace: CapabilityLanePace

    def __post_init__(self) -> None:
        if type(self.spec) is not CapabilityLaneSpec:
            raise TypeError("spec must be an exact CapabilityLaneSpec")
        if type(self.capability) is not BoundAnalysisCapability:
            raise TypeError("capability must be an exact BoundAnalysisCapability")
        if self.capability.identity != self.spec.registration.definition.identity:
            raise ValueError("capability identity does not match lane definition")
        if not isinstance(self.status_board, CapabilityStatusBoard):
            raise TypeError("status_board must retain lane status facts")
        if type(self.status_board.stop_event) is not asyncio.Event:
            raise TypeError("status_board must own an exact asyncio.Event")
        if not callable(self.pace):
            raise TypeError("pace must be callable")

    @property
    def stop_event(self) -> asyncio.Event:
        return self.status_board.stop_event
