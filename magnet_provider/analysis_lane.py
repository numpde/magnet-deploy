"""Compose one analysis implementation's process-lane inputs."""

from __future__ import annotations

from dataclasses import dataclass
from provider_core.api import ProviderAPI

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    require_analysis_runtime_owner,
)
from magnet_provider.analysis_contract import (
    ProviderAnalysisProcessor,
    RunAuthority,
    require_provider_analysis_processor,
)
from magnet_provider.provider_policy import AnalysisLanePolicy


@dataclass(frozen=True, slots=True)
class ConfiguredAnalysisLane:
    """Bind one product implementation to its decoded generic lane policy."""

    implementation: AnalysisImplementation
    policy: AnalysisLanePolicy

    def __post_init__(self) -> None:
        if type(self.implementation) is not AnalysisImplementation:
            raise TypeError("implementation must be an AnalysisImplementation")
        if type(self.policy) is not AnalysisLanePolicy:
            raise TypeError("policy must be an AnalysisLanePolicy")


@dataclass(frozen=True, slots=True, kw_only=True)
class RunningAnalysisLane:
    """Retain one configured lane, run authority, owner, and processor."""

    configured: ConfiguredAnalysisLane
    authority: RunAuthority
    runtime_owner: AnalysisRuntimeOwner
    processor: ProviderAnalysisProcessor

    def __post_init__(self) -> None:
        if type(self.configured) is not ConfiguredAnalysisLane:
            raise TypeError("configured must be a ConfiguredAnalysisLane")
        if type(self.authority) is not RunAuthority:
            raise TypeError("authority must be a RunAuthority")
        require_analysis_runtime_owner(self.runtime_owner)
        require_provider_analysis_processor(self.processor)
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


@dataclass(frozen=True, slots=True)
class LaneApis:
    """Independent exchange owners for serial intake, observation and progress."""

    intake: ProviderAPI
    observation: ProviderAPI
    progress: ProviderAPI
