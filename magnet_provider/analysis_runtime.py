"""Define the process-facing lifetime of one analysis implementation."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast, Protocol

from magnet_provider.analysis_contract import ProviderAnalysisProcessor


_CLEANUP_OPERATION = re.compile(r"[a-z][a-z0-9_]{0,63}", re.ASCII)


class AnalysisRuntimeCleanupError(RuntimeError):
    """The bounded child cleanup operations that failed after all were tried."""

    def __init__(self, operations: tuple[str, ...]) -> None:
        if (
            type(operations) is not tuple
            or not operations
            or len(set(operations)) != len(operations)
            or any(
                type(operation) is not str
                or _CLEANUP_OPERATION.fullmatch(operation) is None
                for operation in operations
            )
        ):
            raise ValueError("cleanup operations must be unique bounded names")
        self.operations = operations
        super().__init__("analysis runtime cleanup failed")


class AnalysisRuntimeOwner(Protocol):
    async def interrupt(self) -> None: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class PreparedRuntimeActivation:
    """Retain a resource-free plan for constructing and activating one owner.

    ``construct_owner`` acquires no live resources and returns an immediately
    closable owner. Generic code validates and publishes that owner before
    calling ``activate_owner``. Successful activation returns the processor
    retained by the running lane.
    """

    construct_owner: Callable[[], object]
    activate_owner: Callable[[AnalysisRuntimeOwner], ProviderAnalysisProcessor]


def require_prepared_runtime_activation(
    value: object,
    /,
) -> PreparedRuntimeActivation:
    """Return one exact activation plan without invoking either phase."""

    if type(value) is not PreparedRuntimeActivation:
        raise TypeError("runtime activation must be a PreparedRuntimeActivation")
    if not callable(value.construct_owner):
        raise TypeError("runtime activation construct_owner must be callable")
    if not callable(value.activate_owner):
        raise TypeError("runtime activation activate_owner must be callable")
    return value


def require_analysis_runtime_owner(value: object) -> AnalysisRuntimeOwner:
    """Return one owner only when both cleanup ports are callable."""

    if not callable(getattr(value, "interrupt", None)):
        raise TypeError("runtime.interrupt must be callable")
    if not callable(getattr(value, "aclose", None)):
        raise TypeError("runtime.aclose must be callable")
    return cast(AnalysisRuntimeOwner, value)
