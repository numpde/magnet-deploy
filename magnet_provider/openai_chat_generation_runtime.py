"""Own resources for analyses that opt into OpenAI chat plus generation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol, TypeVar

import httpx

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.openai_chat_interpreter import OpenAIChatEndpoints


class _BindEndpoints(Protocol):
    def __call__(
        self,
        *,
        http_client: httpx.AsyncClient,
    ) -> OpenAIChatEndpoints: ...


class _GenerationBackend(Protocol):
    async def aclose(self) -> None: ...


_BackendT = TypeVar("_BackendT", bound=_GenerationBackend)


class OpenAIChatGenerationRuntime:
    """Acquire and close one OpenAI chat client and generation backend."""

    def __init__(self) -> None:
        self._interpreter_http: httpx.AsyncClient | None = None
        self._interpreter_endpoints: OpenAIChatEndpoints | None = None
        self._generation_backend: _GenerationBackend | None = None
        self._local_close_task: asyncio.Task[tuple[str, ...]] | None = None
        self._close_task: asyncio.Task[tuple[str, ...]] | None = None

    def acquire(
        self,
        *,
        bind_interpreter_endpoints: _BindEndpoints,
        open_generation_backend: Callable[[], _BackendT],
    ) -> tuple[OpenAIChatEndpoints, _BackendT]:
        """Retain resources for binding-owned processor construction."""

        if (
            self._interpreter_http is not None
            or self._local_close_task is not None
        ):
            raise RuntimeError("OpenAI chat generation runtime is not available")

        interpreter_http = httpx.AsyncClient(timeout=None, trust_env=False)
        self._interpreter_http = interpreter_http
        endpoints = bind_interpreter_endpoints(http_client=interpreter_http)
        self._interpreter_endpoints = endpoints

        generation_backend = open_generation_backend()
        self._generation_backend = generation_backend
        return endpoints, generation_backend

    async def interrupt(self) -> None:
        """Interrupt local I/O before joining effectful parent work."""

        if self._local_close_task is None:
            self._local_close_task = asyncio.create_task(self._interrupt())
        failures = await _join_cleanup(self._local_close_task)
        _raise_cleanup_failures(failures)

    async def aclose(self) -> None:
        """Join releases, then close every local child at least once."""

        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        failures = await _join_cleanup(self._close_task)
        _raise_cleanup_failures(failures)

    async def _interrupt(self) -> tuple[str, ...]:
        operations = []
        if self._interpreter_http is not None:
            operations.append(
                ("interpreter_http_close", self._interpreter_http.aclose())
            )
        if self._generation_backend is not None:
            operations.append(
                (
                    "generation_backend_close",
                    self._generation_backend.aclose(),
                )
            )
        if not operations:
            return ()
        results = await asyncio.gather(
            *(cleanup for _, cleanup in operations),
            return_exceptions=True,
        )
        return _cleanup_failures(operations, results)

    async def _close(self) -> tuple[str, ...]:
        failures = []
        interrupted = self._local_close_task is not None
        if not interrupted:
            failures.extend(await self._join_response_releases())
        if self._local_close_task is None:
            self._local_close_task = asyncio.create_task(self._interrupt())
        else:
            interrupted = True
        failures.extend(await _join_cleanup(self._local_close_task))
        if interrupted:
            failures.extend(await self._join_response_releases())
        return tuple(dict.fromkeys(failures))

    async def _join_response_releases(self) -> tuple[str, ...]:
        endpoints = self._interpreter_endpoints
        if endpoints is None:
            return ()
        try:
            await endpoints.join_response_releases()
        except Exception:
            return ("interpreter_response_release_join",)
        return ()


def _cleanup_failures(
    operations: list[tuple[str, object]],
    results: list[object],
) -> tuple[str, ...]:
    failures = []
    for (operation, _), result in zip(operations, results, strict=True):
        if isinstance(result, Exception):
            failures.append(operation)
        elif isinstance(result, BaseException):
            raise result
    return tuple(failures)


async def _join_cleanup(task: asyncio.Task[tuple[str, ...]]) -> tuple[str, ...]:
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError()
    return result


def _raise_cleanup_failures(failures: tuple[str, ...]) -> None:
    if failures:
        raise AnalysisRuntimeCleanupError(failures)
