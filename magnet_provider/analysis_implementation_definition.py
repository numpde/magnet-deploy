"""Declare one analysis implementation without acquiring live resources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_runtime import AnalysisRuntime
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


class _DocumentAnalysisImplementationPreparer(Protocol):
    def __call__(self, raw: bytes, /) -> PreparedAnalysisRuntime: ...


def prepare_document_analysis_implementation(
    document: LocalDocumentSpec,
    prepare: _DocumentAnalysisImplementationPreparer,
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


@dataclass(frozen=True, slots=True)
class AnalysisImplementationDefinition:
    identity: AnalysisImplementationIdentity
    result_schema_id: str
    maximum_result_bytes: int
    failure_policy_path: Path
    parse_failure_policy: FailurePolicyParser
    terminal_state_slot: str
    hello_description_path: Path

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
class ProductAnalysisImplementation:
    """Pair one implementation definition with product-owned preparation."""

    definition: AnalysisImplementationDefinition
    prepare: AnalysisImplementationPreparer


def _validate_preparation_evidence(value: object, name: str) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_PREPARATION_EVIDENCE_CHARACTERS
        or _PREPARATION_EVIDENCE.fullmatch(value) is None
    ):
        raise ValueError(f"preparation {name} must be a bounded lower-snake code")
