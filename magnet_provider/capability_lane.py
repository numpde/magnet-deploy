"""Compose one capability's static process-lane inputs."""

from __future__ import annotations

from dataclasses import dataclass

from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.startup_documents import CapabilityProcessConfig


@dataclass(frozen=True, slots=True)
class CapabilityLaneSpec:
    definition: CapabilityDefinition
    config: CapabilityProcessConfig

    def __post_init__(self) -> None:
        if type(self.definition) is not CapabilityDefinition:
            raise TypeError("definition must be an exact CapabilityDefinition")
        if type(self.config) is not CapabilityProcessConfig:
            raise TypeError("config must be an exact CapabilityProcessConfig")
