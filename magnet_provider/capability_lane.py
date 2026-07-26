"""Compose one capability's static process-lane inputs."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from magnet_provider.analysis_capability import BoundAnalysisCapability
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.provider_http import ProviderHttpClient
from magnet_provider.startup_documents import CapabilityProcessConfig
from magnet_provider.terminal_intent import TerminalIntentRecoveryStore


CapabilityLanePace: TypeAlias = Callable[
    [asyncio.Event | None, float], Awaitable[bool]
]


@dataclass(frozen=True, slots=True)
class CapabilityLaneSpec:
    definition: CapabilityDefinition
    config: CapabilityProcessConfig

    def __post_init__(self) -> None:
        if type(self.definition) is not CapabilityDefinition:
            raise TypeError("definition must be an exact CapabilityDefinition")
        if type(self.config) is not CapabilityProcessConfig:
            raise TypeError("config must be an exact CapabilityProcessConfig")


@dataclass(frozen=True, slots=True)
class CapabilityLaneContext:
    """Retain borrowed process ports without acquiring their lifecycle."""

    spec: CapabilityLaneSpec
    capability: BoundAnalysisCapability
    provider_client: ProviderHttpClient
    terminal_intents: TerminalIntentRecoveryStore
    status_path: Path
    stop_event: asyncio.Event
    pace: CapabilityLanePace

    def __post_init__(self) -> None:
        if type(self.spec) is not CapabilityLaneSpec:
            raise TypeError("spec must be an exact CapabilityLaneSpec")
        if type(self.capability) is not BoundAnalysisCapability:
            raise TypeError("capability must be an exact BoundAnalysisCapability")
        if self.capability.identity != self.spec.definition.identity:
            raise ValueError("capability identity does not match lane definition")
        if not isinstance(self.status_path, Path):
            raise TypeError("status_path must be a Path")
        if type(self.stop_event) is not asyncio.Event:
            raise TypeError("stop_event must be an exact asyncio.Event")
        if not callable(self.pace):
            raise TypeError("pace must be callable")
