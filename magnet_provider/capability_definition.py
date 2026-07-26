"""Declare one analysis capability without acquiring its live resources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Protocol

import httpx

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.attempt_outcome import (
    MAX_CANONICAL_RESULT_BYTES,
    require_result_schema_id,
)
from magnet_provider.controller import AnalysisFailurePolicy
from magnet_provider.startup_documents import CapabilityProcessConfig


_STATE_SLOT = re.compile(
    r"[a-z][a-z0-9]*(?:[.-][a-z0-9]+)*[.]json",
    re.ASCII,
)
_MAX_STATE_SLOT_CHARACTERS = 128


class FailurePolicyParser(Protocol):
    def __call__(self, raw: bytes, /) -> AnalysisFailurePolicy: ...


class RuntimeConstructor(Protocol):
    def __call__(self) -> AnalysisRuntime: ...


class RuntimePreparer(Protocol):
    def __call__(
        self,
        runtime: AnalysisRuntime,
        config: CapabilityProcessConfig,
        /,
    ) -> None: ...


class StartupValidator(Protocol):
    def __call__(
        self,
        config: CapabilityProcessConfig,
        /,
        *,
        interpreter_http: httpx.AsyncClient,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class CapabilityDefinition:
    identity: CapabilityIdentity
    result_schema_id: str
    maximum_result_bytes: int
    failure_policy_path: Path
    parse_failure_policy: FailurePolicyParser
    construct_runtime: RuntimeConstructor
    prepare_runtime: RuntimePreparer
    validate_startup: StartupValidator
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
    _validate_runtime_hooks(definition)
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


def _validate_runtime_hooks(definition: CapabilityDefinition) -> None:
    for name in ("construct_runtime", "prepare_runtime", "validate_startup"):
        if not callable(getattr(definition, name)):
            raise TypeError(f"{name} must be callable")


def _validate_state_slot(value: object) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_STATE_SLOT_CHARACTERS
        or _STATE_SLOT.fullmatch(value) is None
    ):
        raise ValueError("terminal_state_slot must be a bounded .json filename")
