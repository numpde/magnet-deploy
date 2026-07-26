"""Define the process-facing lifetime of one bound analysis capability."""

from __future__ import annotations

import re
from typing import Protocol

from magnet_provider.controller import ProviderAnalysisProcessor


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


class CapabilityResourceOwner(Protocol):
    async def interrupt(self) -> None: ...

    async def aclose(self) -> None: ...


class AnalysisRuntime(CapabilityResourceOwner, Protocol):
    @property
    def runner_ref(self) -> str: ...

    @property
    def runner_contract_id(self) -> str: ...

    @property
    def processor(self) -> ProviderAnalysisProcessor: ...
