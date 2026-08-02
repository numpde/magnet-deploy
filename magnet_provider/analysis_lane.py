"""Compose one analysis implementation's process-lane inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeAlias

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    require_analysis_runtime_owner,
)
from magnet_provider.controller import ProviderAnalysisProcessor, RunAuthority
from magnet_provider.provider_policy import AnalysisLanePolicy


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
class ConfiguredAnalysisLane:
    """Bind one product implementation to its decoded generic lane policy."""

    implementation: AnalysisImplementation
    policy: AnalysisLanePolicy


@dataclass(frozen=True, slots=True, kw_only=True)
class RunningAnalysisLane:
    """Retain one configured lane, run authority, owner, and processor."""

    configured: ConfiguredAnalysisLane
    authority: RunAuthority
    runtime_owner: AnalysisRuntimeOwner
    processor: ProviderAnalysisProcessor

    def __post_init__(self) -> None:
        require_analysis_runtime_owner(self.runtime_owner)
        analysis_kind_ref = self.identity.analysis_kind_ref
        if self.authority.generation.analysis_kind_ref != analysis_kind_ref:
            raise ValueError(
                "implementation authority analysis kind does not match identity"
            )
        processor_kind = getattr(self.processor, "analysis_kind_ref", None)
        if processor_kind is None:
            raise TypeError("processor.analysis_kind_ref must be available")
        if processor_kind != analysis_kind_ref:
            raise ValueError(
                "implementation processor analysis kind does not match identity"
            )

    @property
    def identity(self) -> AnalysisImplementationIdentity:
        return self.configured.implementation.identity
