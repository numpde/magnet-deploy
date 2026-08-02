"""Compose one analysis implementation's process-lane inputs."""

from __future__ import annotations

from dataclasses import dataclass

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
