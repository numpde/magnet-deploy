"""Declare one analysis implementation's static contracts and preparation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import re

from magnet_provider.analysis_contract import AnalysisFailurePolicy
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.analysis_runtime import PreparedRuntimeActivation
from magnet_provider.attempt_outcome import (
    AttemptOutcomeError,
    require_maximum_result_bytes,
    require_result_schema_id,
)
from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)


class ScientificRetryNotImplemented(NotImplementedError):
    """The requested scientific retry policy is not available yet."""


def require_no_scientific_retry(value: object) -> None:
    """Admit the deploy-first policy before acquiring an implementation."""
    if type(value) is not dict or set(value) != {"max_retries"}:
        raise ValueError("scientific_retry must contain only max_retries")
    count = value["max_retries"]
    if type(count) is not int or count < 0:
        raise ValueError("scientific_retry.max_retries must be a nonnegative integer")
    if count:
        raise ScientificRetryNotImplemented(
            f"Cannot start the implementation: scientific_retry.max_retries={count}; "
            "only 0 is supported until scientific retries are implemented."
        )


_RUNNER_REF = re.compile(r"[a-z0-9][a-z0-9_]*", re.ASCII)
_CONTRACT_ID = re.compile(r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*", re.ASCII)
_IMPLEMENTATION_REF = re.compile(
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*",
    re.ASCII,
)
_MAX_IDENTITY_FIELD_CHARACTERS = 128
_PREPARATION_EVIDENCE = re.compile(
    r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*",
    re.ASCII,
)
_MAX_PREPARATION_EVIDENCE_CHARACTERS = 64


@dataclass(frozen=True, slots=True)
class AnalysisImplementationIdentity:
    implementation_ref: str
    analysis_kind_ref: str

    def __post_init__(self) -> None:
        _validate_identity(self)


@dataclass(frozen=True, slots=True)
class RunnerContractRequirement:
    runner_ref: str
    runner_contract_id: str

    def __post_init__(self) -> None:
        _require_key("runner_ref", self.runner_ref, _RUNNER_REF)
        _require_key(
            "runner_contract_id",
            self.runner_contract_id,
            _CONTRACT_ID,
        )


class AnalysisImplementationPreparationError(RuntimeError):
    """Carry binding-owned safe codes across the generic startup boundary.

    Raw parser, filesystem, endpoint, and secret-bearing exception text must
    not cross this boundary; the generic process receives only reviewed codes.
    """

    def __init__(self, *, stage: str, reason: str) -> None:
        self.stage = require_analysis_implementation_preparation_evidence(stage)
        self.reason = require_analysis_implementation_preparation_evidence(reason)
        super().__init__(f"{stage}: {reason}")


def prepare_document_analysis_implementation(
    document: LocalDocumentSpec,
    prepare: Callable[[bytes], PreparedRuntimeActivation],
) -> PreparedRuntimeActivation:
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
    runner_requirement: RunnerContractRequirement | None
    result_schema_id: str
    maximum_result_bytes: int
    failure_policy_path: Path
    parse_failure_policy: Callable[[bytes], AnalysisFailurePolicy]
    hello_description_path: Path
    prepare: Callable[[], PreparedRuntimeActivation]

    def __post_init__(self) -> None:
        if type(self.identity) is not AnalysisImplementationIdentity:
            raise TypeError("identity must be an AnalysisImplementationIdentity")
        if self.runner_requirement is not None and type(
            self.runner_requirement
        ) is not RunnerContractRequirement:
            raise TypeError(
                "runner_requirement must be a RunnerContractRequirement or None"
            )
        try:
            require_result_schema_id(self.result_schema_id)
        except AttemptOutcomeError:
            raise ValueError("result_schema_id is invalid") from None
        try:
            require_maximum_result_bytes(self.maximum_result_bytes)
        except AttemptOutcomeError:
            raise ValueError("maximum_result_bytes is invalid") from None
        _require_absolute_path("failure_policy_path", self.failure_policy_path)
        if not callable(self.parse_failure_policy):
            raise TypeError("parse_failure_policy must be callable")
        _require_absolute_path(
            "hello_description_path", self.hello_description_path
        )
        if not callable(self.prepare):
            raise TypeError("prepare must be callable")


def is_implementation_ref(value: object, /) -> bool:
    """Return whether a value is one bounded implementation reference."""

    return (
        type(value) is str
        and len(value) <= _MAX_IDENTITY_FIELD_CHARACTERS
        and _IMPLEMENTATION_REF.fullmatch(value) is not None
    )


def _validate_identity(identity: AnalysisImplementationIdentity) -> None:
    if not is_implementation_ref(identity.implementation_ref):
        raise ValueError(
            "implementation_ref must be a bounded lower-snake identifier"
        )
    if not is_analysis_kind_ref(identity.analysis_kind_ref):
        raise ValueError("analysis_kind_ref must be a bounded lower-snake key")


def _require_absolute_path(name: str, value: object) -> None:
    if not isinstance(value, Path):
        raise TypeError(f"{name} must be a Path")
    if not value.is_absolute():
        raise ValueError(f"{name} must be absolute")


def _require_key(name: str, value: object, contract: re.Pattern[str]) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if (
        len(value) > _MAX_IDENTITY_FIELD_CHARACTERS
        or contract.fullmatch(value) is None
    ):
        raise ValueError(f"{name} must be a bounded reviewed identifier")


def require_analysis_implementation_preparation_evidence(
    value: object,
    /,
) -> str:
    """Return one bounded safe code for generic startup diagnostics."""

    if (
        type(value) is not str
        or len(value) > _MAX_PREPARATION_EVIDENCE_CHARACTERS
        or _PREPARATION_EVIDENCE.fullmatch(value) is None
    ):
        raise ValueError("preparation evidence must be a bounded lower-snake code")
    return value
