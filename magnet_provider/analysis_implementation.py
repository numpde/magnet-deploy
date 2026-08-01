"""Declare and bind one analysis implementation to its runtime authority."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import cast, Protocol

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    ProviderAnalysisProcessor,
    RunAuthority,
)
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)


_RUNNER_REF = re.compile(r"[a-z0-9][a-z0-9_]*", re.ASCII)
_CONTRACT_ID = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*", re.ASCII)
_IMPLEMENTATION_REF = re.compile(
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*",
    re.ASCII,
)
_MAX_IDENTITY_FIELD_CHARACTERS = 128
_STATE_SLOT = re.compile(
    r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*[.]json",
    re.ASCII,
)
_MAX_STATE_SLOT_CHARACTERS = 128
_PREPARATION_EVIDENCE = re.compile(
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*",
    re.ASCII,
)
_MAX_PREPARATION_EVIDENCE_CHARACTERS = 64


@dataclass(frozen=True, slots=True)
class AnalysisImplementationIdentity:
    implementation_ref: str
    analysis_kind_ref: str
    runner_ref: str
    runner_contract_id: str

    def __post_init__(self) -> None:
        _validate_identity(self)


class FailurePolicyParser(Protocol):
    def __call__(self, raw: bytes, /) -> AnalysisFailurePolicy: ...


class RuntimeConstructor(Protocol):
    def __call__(self) -> AnalysisRuntime: ...


class RuntimePreparer(Protocol):
    def __call__(
        self,
        runtime: AnalysisRuntime,
        /,
    ) -> None: ...


class AnalysisImplementationPreparationError(RuntimeError):
    """Carry binding-owned safe codes across the generic startup boundary.

    Raw parser, filesystem, endpoint, and secret-bearing exception text must
    not cross this boundary; the generic process receives only reviewed codes.
    """

    def __init__(self, *, stage: str, reason: str) -> None:
        _validate_preparation_evidence(stage, "stage")
        _validate_preparation_evidence(reason, "reason")
        self.stage = stage
        self.reason = reason
        super().__init__(f"{stage}: {reason}")


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedAnalysisRuntime:
    """Retain a resource-free activation plan.

    ``construct_runtime`` must acquire no live resources. Resource acquisition
    belongs to ``prepare_runtime``, after the process has published the owner.
    """

    construct_runtime: RuntimeConstructor
    prepare_runtime: RuntimePreparer


class AnalysisImplementationPreparer(Protocol):
    def __call__(self) -> PreparedAnalysisRuntime: ...


def prepare_document_analysis_implementation(
    document: LocalDocumentSpec,
    prepare: Callable[[bytes], PreparedAnalysisRuntime],
) -> PreparedAnalysisRuntime:
    """Snapshot binding bytes mechanically, then delegate their meaning."""

    try:
        raw = read_bounded_regular_file(
            document.path,
            maximum_bytes=document.maximum_bytes,
        )
    except LocalInputSnapshotError as error:
        raise AnalysisImplementationPreparationError(
            stage="binding_document",
            reason=error.reason.value,
        ) from None
    return prepare(raw)


@dataclass(frozen=True, slots=True, kw_only=True)
class AnalysisImplementation:
    identity: AnalysisImplementationIdentity
    result_schema_id: str
    maximum_result_bytes: int
    failure_policy_path: Path
    parse_failure_policy: FailurePolicyParser
    terminal_state_slot: str
    hello_description_path: Path
    prepare: AnalysisImplementationPreparer

    def __post_init__(self) -> None:
        if (
            type(self.terminal_state_slot) is not str
            or len(self.terminal_state_slot) > _MAX_STATE_SLOT_CHARACTERS
            or _STATE_SLOT.fullmatch(self.terminal_state_slot) is None
        ):
            raise ValueError(
                "terminal_state_slot must be a bounded .json filename"
            )


@dataclass(frozen=True, slots=True)
class NamedAnalysisRuntimeOwner:
    identity: AnalysisImplementationIdentity
    owner: AnalysisRuntime

    def __post_init__(self) -> None:
        if not callable(getattr(self.owner, "interrupt", None)):
            raise TypeError("runtime.interrupt must be callable")
        if not callable(getattr(self.owner, "aclose", None)):
            raise TypeError("runtime.aclose must be callable")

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


def _validate_preparation_evidence(value: object, name: str) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_PREPARATION_EVIDENCE_CHARACTERS
        or _PREPARATION_EVIDENCE.fullmatch(value) is None
    ):
        raise ValueError(f"preparation {name} must be a bounded lower-snake code")


def _validate_binding(
    binding: BoundAnalysisImplementation,
) -> ProviderAnalysisProcessor:
    processor = getattr(binding.runtime_owner.owner, "processor", None)
    if processor is None:
        raise TypeError("runtime.processor must be available") from None
    processor = cast(ProviderAnalysisProcessor, processor)
    analysis_kind_ref = binding.identity.analysis_kind_ref
    if binding.authority.generation.analysis_kind_ref != analysis_kind_ref:
        raise ValueError(
            "implementation authority analysis kind does not match identity"
        )
    processor_kind = processor.analysis_kind_ref
    if processor_kind != analysis_kind_ref:
        raise ValueError(
            "implementation processor analysis kind does not match identity"
        )
    return processor
