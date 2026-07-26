"""Own the live local resources behind one E01 analysis processor."""

from __future__ import annotations

import asyncio
from typing import Protocol

import httpx

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.openai_chat_interpreter import OpenAIChatEndpoints
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import E01AnalysisProcessor
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_boot_owner import (
    E01RunnerBootOwner,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_session import (
    RUNNER_CONTRACT_ID,
)


RUNNER_REF = "e_01_jvae_nmrexp"


class LoadInterpreterEndpoints(Protocol):
    def __call__(
        self,
        *,
        interpreter_http: httpx.AsyncClient,
    ) -> OpenAIChatEndpoints: ...


class E01Runtime:
    """Bind and close the interpreter and runner resources for E01."""

    def __init__(self) -> None:
        self._interpreter_http: httpx.AsyncClient | None = None
        self._interpreter_endpoints: OpenAIChatEndpoints | None = None
        self._runner_owner: E01RunnerBootOwner | None = None
        self._processor: E01AnalysisProcessor | None = None
        self._local_close_task: asyncio.Task[tuple[str, ...]] | None = None
        self._close_task: asyncio.Task[tuple[str, ...]] | None = None

    def prepare(
        self,
        *,
        load_interpreter_endpoints: LoadInterpreterEndpoints,
        interpretation_timeout_seconds: float,
        runner_socket_path: str,
        runner_startup_timeout_seconds: float,
        runner_request_timeout_seconds: float,
    ) -> None:
        """Construct one processor while retaining every acquired resource."""

        if self._interpreter_http is not None or self._local_close_task is not None:
            raise RuntimeError("E01 runtime preparation is not available")
        endpoints = self._prepare_interpreter(load_interpreter_endpoints)
        runner = self._prepare_runner(
            runner_socket_path,
            runner_startup_timeout_seconds,
            runner_request_timeout_seconds,
        )
        processor = self._construct_processor(
            endpoints, runner, interpretation_timeout_seconds
        )
        self._processor = processor

    @property
    def processor(self) -> E01AnalysisProcessor:
        processor = self._processor
        if processor is None:
            raise RuntimeError("E01 runtime is not prepared")
        return processor

    @property
    def runner_ref(self) -> str:
        return RUNNER_REF

    @property
    def runner_contract_id(self) -> str:
        return RUNNER_CONTRACT_ID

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

    def _prepare_interpreter(
        self,
        load: LoadInterpreterEndpoints,
    ) -> OpenAIChatEndpoints:
        interpreter_http = httpx.AsyncClient(timeout=None, trust_env=False)
        self._interpreter_http = interpreter_http
        endpoints = load(interpreter_http=interpreter_http)
        self._interpreter_endpoints = endpoints
        return endpoints

    def _prepare_runner(
        self,
        socket_path: str,
        startup_timeout: float,
        request_timeout: float,
    ) -> E01RunnerBootOwner:
        runner = E01RunnerBootOwner(
            socket_path=socket_path,
            startup_timeout=startup_timeout,
            request_timeout=request_timeout,
        )
        self._runner_owner = runner
        return runner

    def _construct_processor(
        self,
        endpoints: OpenAIChatEndpoints,
        runner: E01RunnerBootOwner,
        timeout: float,
    ) -> E01AnalysisProcessor:
        return E01AnalysisProcessor(
            interpreter_endpoints=endpoints.endpoints,
            interpretation_timeout_seconds=timeout,
            generator=runner,
        )

    async def _interrupt(self) -> tuple[str, ...]:
        operations = []
        if self._interpreter_http is not None:
            operations.append(
                ("interpreter_http_close", self._interpreter_http.aclose())
            )
        if self._runner_owner is not None:
            operations.append(("runner_close", self._runner_owner.aclose()))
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
        except Exception:
            break
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError()
    return result


def _raise_cleanup_failures(failures: tuple[str, ...]) -> None:
    if failures:
        raise AnalysisRuntimeCleanupError(failures)
