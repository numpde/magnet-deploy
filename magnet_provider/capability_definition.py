"""Declare one analysis capability without acquiring its live resources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.attempt_outcome import (
    MAX_CANONICAL_RESULT_BYTES,
    require_result_schema_id,
)
from magnet_provider.controller import AnalysisFailurePolicy
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)


_STATE_SLOT = re.compile(
    r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*[.]json",
    re.ASCII,
)
_MAX_STATE_SLOT_CHARACTERS = 128
_PREPARATION_EVIDENCE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", re.ASCII)
_MAX_PREPARATION_EVIDENCE_CHARACTERS = 64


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


class CapabilityPreparationError(RuntimeError):
    """Carry binding-owned safe codes across the generic startup boundary.

    Raw parser, filesystem, endpoint, and secret-bearing exception text must
    not cross this boundary; the generic process receives only reviewed codes.
    """

    def __init__(self, stage: str, reason: str) -> None:
        _validate_preparation_evidence(stage, "stage")
        _validate_preparation_evidence(reason, "reason")
        self.stage = stage
        self.reason = reason
        super().__init__(f"{stage}: {reason}")


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedCapabilityBinding:
    """Retain a resource-free activation plan.

    ``construct_runtime`` must acquire no live resources. Resource acquisition
    belongs to ``prepare_runtime``, after the process has published the owner.
    """

    construct_runtime: RuntimeConstructor
    prepare_runtime: RuntimePreparer


class CapabilityBindingPreparer(Protocol):
    def __call__(self) -> PreparedCapabilityBinding: ...


class _DocumentCapabilityBindingPreparer(Protocol):
    def __call__(self, raw: bytes, /) -> PreparedCapabilityBinding: ...


def prepare_document_capability_binding(
    document: LocalDocumentSpec,
    prepare: _DocumentCapabilityBindingPreparer,
) -> PreparedCapabilityBinding:
    """Snapshot binding bytes mechanically, then delegate their meaning."""

    try:
        raw = read_bounded_regular_file(
            document.path,
            maximum_bytes=document.maximum_bytes,
        )
    except LocalInputSnapshotError as error:
        raise CapabilityPreparationError(
            "binding_document",
            error.reason.value,
        ) from None
    return prepare(raw)


@dataclass(frozen=True, slots=True)
class CapabilityDefinition:
    identity: CapabilityIdentity
    result_schema_id: str
    maximum_result_bytes: int
    failure_policy_path: Path
    parse_failure_policy: FailurePolicyParser
    terminal_state_slot: str

    def __post_init__(self) -> None:
        _validate_definition(self)


def _validate_definition(definition: CapabilityDefinition) -> None:
    if type(definition) is not CapabilityDefinition:
        raise TypeError("definition must be an exact CapabilityDefinition")
    if type(definition.identity) is not CapabilityIdentity:
        raise TypeError("identity must be an exact CapabilityIdentity")
    require_result_schema_id(definition.result_schema_id)
    _validate_result_limit(definition.maximum_result_bytes)
    _validate_failure_policy_source(definition)
    _validate_state_slot(definition.terminal_state_slot)


def _validate_result_limit(value: object) -> None:
    if type(value) is not int or not 0 < value <= MAX_CANONICAL_RESULT_BYTES:
        raise ValueError("maximum_result_bytes must fit the provider transport")


def _validate_failure_policy_source(definition: CapabilityDefinition) -> None:
    if not isinstance(definition.failure_policy_path, Path):
        raise TypeError("failure_policy_path must be a Path")
    if not definition.failure_policy_path.is_absolute():
        raise ValueError("failure_policy_path must be absolute")
    if not callable(definition.parse_failure_policy):
        raise TypeError("parse_failure_policy must be callable")


def _validate_state_slot(value: object) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_STATE_SLOT_CHARACTERS
        or _STATE_SLOT.fullmatch(value) is None
    ):
        raise ValueError("terminal_state_slot must be a bounded .json filename")


def _validate_preparation_evidence(value: object, name: str) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_PREPARATION_EVIDENCE_CHARACTERS
        or _PREPARATION_EVIDENCE.fullmatch(value) is None
    ):
        raise ValueError(f"preparation {name} must be a bounded lower-snake code")
