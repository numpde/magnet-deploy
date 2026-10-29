"""Own interpreter endpoint transports and one generation backend together."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol, TypeVar

from provider_core.task_boundary import contain_task_exit

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.openai_chat_interpreter import OpenAIChatEndpoints


class _BindEndpoints(Protocol):
    def __call__(self) -> OpenAIChatEndpoints: ...


class _GenerationBackend(Protocol):
    async def aclose(self) -> None: ...


_BackendT = TypeVar("_BackendT", bound=_GenerationBackend)


class OpenAIChatGenerationRuntime:
    """Retain partial acquisition and join one cleanup across both close ports."""

    def __init__(self) -> None:
        self._acquisition_started = False
        self._interpreter_endpoints: OpenAIChatEndpoints | None = None
        self._generation_backend: _GenerationBackend | None = None
        self._cleanup_task: asyncio.Task[None] | None = None

    def acquire(self, *, bind_interpreter_endpoints: _BindEndpoints,
                open_generation_backend: Callable[[], _BackendT]) -> tuple[OpenAIChatEndpoints, _BackendT]:
        if self._acquisition_started or self._cleanup_task is not None:
            raise RuntimeError("OpenAI chat generation runtime is not available")
        self._acquisition_started = True
        endpoints = bind_interpreter_endpoints()
        self._interpreter_endpoints = endpoints
        backend = open_generation_backend()
        self._generation_backend = backend
        return endpoints, backend

    async def interrupt(self) -> None:
        await self._retire_once()

    async def aclose(self) -> None:
        await self._retire_once()

    async def _retire_once(self) -> None:
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(contain_task_exit(self._cleanup))
        await _join_cleanup(self._cleanup_task)

    async def _cleanup(self) -> None:
        operations = []
        if self._interpreter_endpoints is not None:
            operations.append(("interpreter_endpoint_retire", self._interpreter_endpoints.retire))
        if self._generation_backend is not None:
            operations.append(("generation_backend_close", self._generation_backend.aclose))
        results = await asyncio.gather(*(contain_task_exit(cleanup) for _, cleanup in operations), return_exceptions=True)
        names, failures = [], []
        for (name, _), result in zip(operations, results, strict=True):
            if isinstance(result, BaseException):
                names.append(name)
                failures.append(result)
        if failures:
            raise AnalysisRuntimeCleanupError(tuple(names)) from BaseExceptionGroup(
                "Interpreter or generation backend cleanup failed.", failures,
            )


async def _join_cleanup(task: asyncio.Task[None]) -> None:
    cancellation = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if task.cancelled():
                break
            if cancellation is None:
                cancellation = error
        except BaseException:
            break
    try:
        task.result()
    except BaseException as cleanup:
        if cancellation is not None:
            raise cancellation from cleanup
        raise
    if cancellation is not None:
        raise cancellation
