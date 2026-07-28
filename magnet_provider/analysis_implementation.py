"""Bind one analysis implementation identity to its authority and runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import cast

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.controller import ProviderAnalysisProcessor, RunAuthority


_RUNNER_REF = re.compile(r"[a-z0-9][a-z0-9_]*", re.ASCII)
_CONTRACT_ID = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*", re.ASCII)
_IMPLEMENTATION_REF = re.compile(
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*",
    re.ASCII,
)
_MAX_IDENTITY_FIELD_CHARACTERS = 128


@dataclass(frozen=True, slots=True)
class AnalysisImplementationIdentity:
    implementation_ref: str
    analysis_kind_ref: str
    runner_ref: str
    runner_contract_id: str

    def __post_init__(self) -> None:
        _validate_identity(self)


@dataclass(frozen=True, slots=True)
class NamedAnalysisRuntimeOwner:
    identity: AnalysisImplementationIdentity
    owner: AnalysisRuntime

    async def interrupt(self) -> None:
        await self.owner.interrupt()

    async def aclose(self) -> None:
        await self.owner.aclose()


@dataclass(frozen=True, slots=True)
class BoundAnalysisImplementation:
    authority: RunAuthority
    runtime_owner: NamedAnalysisRuntimeOwner
    _processor: ProviderAnalysisProcessor = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_processor", _validate_binding(self))

    @property
    def processor(self) -> ProviderAnalysisProcessor:
        return self._processor

    @property
    def identity(self) -> AnalysisImplementationIdentity:
        return self.runtime_owner.identity


def _validate_identity(identity: AnalysisImplementationIdentity) -> None:
    implementation_ref = identity.implementation_ref
    if (
        type(implementation_ref) is not str
        or len(implementation_ref) > _MAX_IDENTITY_FIELD_CHARACTERS
        or _IMPLEMENTATION_REF.fullmatch(implementation_ref) is None
    ):
        raise ValueError(
            "implementation_ref must be a bounded lower-snake identifier"
        )
    if not is_analysis_kind_ref(identity.analysis_kind_ref):
        raise ValueError("analysis_kind_ref must be a bounded lower-snake key")
    _require_key("runner_ref", identity.runner_ref, _RUNNER_REF)
    _require_key("runner_contract_id", identity.runner_contract_id, _CONTRACT_ID)


def _require_key(name: str, value: object, contract: re.Pattern[str]) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if (
        len(value) > _MAX_IDENTITY_FIELD_CHARACTERS
        or contract.fullmatch(value) is None
    ):
        raise ValueError(f"{name} must be a bounded reviewed identifier")


def _validate_binding(
    binding: BoundAnalysisImplementation,
) -> ProviderAnalysisProcessor:
    processor = _require_runtime(binding.runtime_owner.owner)
    _validate_analysis_kind_binding(binding, processor)
    _validate_runner_binding(binding)
    return processor


def _validate_analysis_kind_binding(
    binding: BoundAnalysisImplementation,
    processor: ProviderAnalysisProcessor,
) -> None:
    analysis_kind_ref = binding.identity.analysis_kind_ref
    if binding.authority.generation.analysis_kind_ref != analysis_kind_ref:
        raise ValueError(
            "implementation authority analysis kind does not match identity"
        )
    processor_kind = processor.analysis_kind_ref
    if not is_analysis_kind_ref(processor_kind):
        raise ValueError("implementation processor analysis kind is invalid")
    if processor_kind != analysis_kind_ref:
        raise ValueError(
            "implementation processor analysis kind does not match identity"
        )


def _validate_runner_binding(binding: BoundAnalysisImplementation) -> None:
    runtime = binding.runtime_owner.owner
    runner_ref = getattr(runtime, "runner_ref", None)
    runner_contract_id = getattr(runtime, "runner_contract_id", None)
    if type(runner_ref) is not str:
        raise TypeError("runtime.runner_ref must be an exact str")
    if type(runner_contract_id) is not str:
        raise TypeError("runtime.runner_contract_id must be an exact str")
    if runner_ref != binding.identity.runner_ref:
        raise ValueError("implementation runner ref does not match runtime")
    if runner_contract_id != binding.identity.runner_contract_id:
        raise ValueError("implementation runner contract does not match runtime")


def _require_runtime(runtime: object) -> ProviderAnalysisProcessor:
    if not callable(getattr(runtime, "interrupt", None)):
        raise TypeError("runtime.interrupt must be callable")
    if not callable(getattr(runtime, "aclose", None)):
        raise TypeError("runtime.aclose must be callable")
    processor = getattr(runtime, "processor", None)
    if processor is None:
        raise TypeError("runtime.processor must be available") from None
    return cast(ProviderAnalysisProcessor, processor)
