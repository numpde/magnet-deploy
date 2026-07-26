"""Bind one reviewed capability identity to its authority and live runtime."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import cast

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.analysis_runtime import AnalysisRuntime, CapabilityResourceOwner
from magnet_provider.controller import ProviderAnalysisProcessor, RunAuthority


_RUNNER_REF = re.compile(r"[a-z0-9][a-z0-9_]*", re.ASCII)
_CONTRACT_ID = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*", re.ASCII)
_RESOURCE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)
_MAX_IDENTITY_FIELD_CHARACTERS = 128


@dataclass(frozen=True, slots=True)
class CapabilityIdentity:
    key: str
    analysis_kind_ref: str
    runner_ref: str
    runner_contract_id: str

    def __post_init__(self) -> None:
        _validate_identity(self)


@dataclass(frozen=True, slots=True)
class NamedCapabilityOwner:
    identity: CapabilityIdentity
    resource_name: str
    owner: CapabilityResourceOwner

    def __post_init__(self) -> None:
        _validate_named_owner(self)

    async def interrupt(self) -> None:
        await self.owner.interrupt()

    async def aclose(self) -> None:
        await self.owner.aclose()


@dataclass(frozen=True, slots=True)
class BoundAnalysisCapability:
    authority: RunAuthority
    runtime_owner: NamedCapabilityOwner
    _processor: ProviderAnalysisProcessor = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_processor", _validate_binding(self))

    @property
    def processor(self) -> ProviderAnalysisProcessor:
        return self._processor

    @property
    def identity(self) -> CapabilityIdentity:
        return self.runtime_owner.identity


def _validate_named_owner(owner: NamedCapabilityOwner) -> None:
    if type(owner) is not NamedCapabilityOwner:
        raise TypeError("owner must be an exact NamedCapabilityOwner")
    if type(owner.identity) is not CapabilityIdentity:
        raise TypeError("identity must be an exact CapabilityIdentity")
    if type(owner.resource_name) is not str or _RESOURCE_NAME.fullmatch(
        owner.resource_name
    ) is None:
        raise ValueError("resource_name must be a bounded lower-snake name")


def _validate_identity(identity: CapabilityIdentity) -> None:
    if type(identity) is not CapabilityIdentity:
        raise TypeError("identity must be an exact CapabilityIdentity")
    if type(identity.key) is not str:
        raise TypeError("key must be an exact str")
    if not is_analysis_kind_ref(identity.key):
        raise ValueError("key must be a bounded reviewed identifier")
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
    binding: BoundAnalysisCapability,
) -> ProviderAnalysisProcessor:
    if type(binding) is not BoundAnalysisCapability:
        raise TypeError("binding must be an exact BoundAnalysisCapability")
    if type(binding.authority) is not RunAuthority:
        raise TypeError("authority must be an exact RunAuthority")
    if type(binding.runtime_owner) is not NamedCapabilityOwner:
        raise TypeError("runtime_owner must be an exact NamedCapabilityOwner")
    processor = _require_runtime(binding.runtime_owner.owner)
    _validate_analysis_kind_binding(binding, processor)
    _validate_runner_binding(binding)
    return processor


def _validate_analysis_kind_binding(
    binding: BoundAnalysisCapability,
    processor: ProviderAnalysisProcessor,
) -> None:
    analysis_kind_ref = binding.identity.analysis_kind_ref
    if binding.authority.generation.analysis_kind_ref != analysis_kind_ref:
        raise ValueError("capability authority analysis kind does not match identity")
    processor_kind = processor.analysis_kind_ref
    if not is_analysis_kind_ref(processor_kind):
        raise ValueError("capability processor analysis kind is invalid")
    if processor_kind != analysis_kind_ref:
        raise ValueError("capability processor analysis kind does not match identity")


def _validate_runner_binding(binding: BoundAnalysisCapability) -> None:
    runtime = binding.runtime_owner.owner
    runner_ref = getattr(runtime, "runner_ref", None)
    runner_contract_id = getattr(runtime, "runner_contract_id", None)
    if type(runner_ref) is not str:
        raise TypeError("runtime.runner_ref must be an exact str")
    if type(runner_contract_id) is not str:
        raise TypeError("runtime.runner_contract_id must be an exact str")
    if runner_ref != binding.identity.runner_ref:
        raise ValueError("capability runner ref does not match runtime")
    if runner_contract_id != binding.identity.runner_contract_id:
        raise ValueError("capability runner contract does not match runtime")


def _require_runtime(runtime: object) -> ProviderAnalysisProcessor:
    if not callable(getattr(runtime, "interrupt", None)):
        raise TypeError("runtime.interrupt must be callable")
    if not callable(getattr(runtime, "aclose", None)):
        raise TypeError("runtime.aclose must be callable")
    processor = getattr(runtime, "processor", None)
    if processor is None:
        raise TypeError("runtime.processor must be available") from None
    return cast(ProviderAnalysisProcessor, processor)
