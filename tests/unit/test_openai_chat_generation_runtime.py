from __future__ import annotations

import asyncio
import unittest
from unittest.mock import Mock, patch, sentinel

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.openai_chat_generation_runtime import (
    OpenAIChatGenerationRuntime,
)


_RUNTIME_MODULE = "magnet_provider.openai_chat_generation_runtime"


class _EndpointOwner:
    endpoints = (sentinel.endpoint,)

    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self._events = events
        self._fail = fail

    async def join_response_releases(self) -> None:
        self._events.append("release_join")
        if self._fail:
            raise RuntimeError("release join failed")


class _CloseOwner:
    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        fail: bool = False,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self._name = name
        self._events = events
        self._fail = fail
        self._started = started
        self._release = release
        self.close_calls = 0

    async def aclose(self) -> None:
        self.close_calls += 1
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            await self._release.wait()
        await asyncio.sleep(0)
        self._events.append(self._name)
        if self._fail:
            raise RuntimeError(f"{self._name} failed")


class OpenAIChatGenerationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unacquired_owner_supports_both_cleanup_ports(self) -> None:
        await OpenAIChatGenerationRuntime().interrupt()
        await OpenAIChatGenerationRuntime().aclose()

    def test_acquires_interpreter_then_backend(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        backend = _CloseOwner("backend_close", events)

        def open_http(**_arguments: object) -> object:
            events.append("http")
            return sentinel.http

        def bind(**_arguments: object) -> _EndpointOwner:
            events.append("bind")
            return endpoints

        def open_backend() -> _CloseOwner:
            events.append("backend")
            return backend

        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            side_effect=open_http,
        ) as http:
            result = OpenAIChatGenerationRuntime().acquire(
                bind_interpreter_endpoints=bind,
                open_generation_backend=open_backend,
            )

        self.assertEqual(result, (endpoints, backend))
        self.assertEqual(events, ["http", "bind", "backend"])
        http.assert_called_once_with(timeout=None, trust_env=False)

    async def test_interpreter_failure_prevents_backend_construction(self) -> None:
        events: list[str] = []
        http = _CloseOwner("http_close", events)
        open_backend = Mock()
        runtime = OpenAIChatGenerationRuntime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), self.assertRaisesRegex(ValueError, "endpoints invalid"):
            runtime.acquire(
                bind_interpreter_endpoints=Mock(
                    side_effect=ValueError("endpoints invalid")
                ),
                open_generation_backend=open_backend,
            )

        open_backend.assert_not_called()
        await runtime.aclose()
        self.assertEqual(events, ["http_close"])

    async def test_backend_constructor_failure_retains_interpreter_resources(
        self,
    ) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        runtime = OpenAIChatGenerationRuntime()
        with patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), self.assertRaisesRegex(ValueError, "backend unavailable"):
            runtime.acquire(
                bind_interpreter_endpoints=Mock(return_value=endpoints),
                open_generation_backend=Mock(
                    side_effect=ValueError("backend unavailable")
                ),
            )

        await runtime.aclose()
        self.assertEqual(events, ["release_join", "http_close"])

    def test_rejects_repeated_acquisition_before_new_effects(self) -> None:
        runtime = OpenAIChatGenerationRuntime()
        first_backend = _CloseOwner("backend_close", [])
        second_bind = Mock()
        second_backend = Mock()
        with patch(f"{_RUNTIME_MODULE}.httpx.AsyncClient"):
            runtime.acquire(
                bind_interpreter_endpoints=Mock(
                    return_value=_EndpointOwner([])
                ),
                open_generation_backend=Mock(return_value=first_backend),
            )
            with self.assertRaisesRegex(RuntimeError, "is not available"):
                runtime.acquire(
                    bind_interpreter_endpoints=second_bind,
                    open_generation_backend=second_backend,
                )

        second_bind.assert_not_called()
        second_backend.assert_not_called()

    async def test_graceful_close_attempts_all_children_and_names_failures(
        self,
    ) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events, fail=True)
        http = _CloseOwner("http_close", events, fail=True)
        backend = _CloseOwner("backend_close", events, fail=True)
        runtime = _acquired_runtime(http, endpoints, backend)

        with self.assertRaises(AnalysisRuntimeCleanupError) as raised:
            await runtime.aclose()

        self.assertEqual(events[0], "release_join")
        self.assertEqual(set(events[1:]), {"http_close", "backend_close"})
        self.assertEqual(
            raised.exception.operations,
            (
                "interpreter_response_release_join",
                "interpreter_http_close",
                "generation_backend_close",
            ),
        )

    async def test_interrupt_precedes_release_join_and_closes_once(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        backend = _CloseOwner("backend_close", events)
        runtime = _acquired_runtime(http, endpoints, backend)

        await runtime.interrupt()
        self.assertNotIn("release_join", events)
        await runtime.aclose()

        self.assertEqual(events[-1], "release_join")
        self.assertEqual((http.close_calls, backend.close_calls), (1, 1))

    async def test_backend_and_interpreter_close_start_together(self) -> None:
        events: list[str] = []
        http_started = asyncio.Event()
        backend_started = asyncio.Event()
        release = asyncio.Event()
        http = _CloseOwner(
            "http_close",
            events,
            started=http_started,
            release=release,
        )
        backend = _CloseOwner(
            "backend_close",
            events,
            started=backend_started,
            release=release,
        )
        runtime = _acquired_runtime(http, _EndpointOwner(events), backend)

        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(http_started.wait(), backend_started.wait())
        self.assertFalse(closing.done())
        release.set()
        await closing

    async def test_cancelled_close_joins_both_children_once(self) -> None:
        events: list[str] = []
        http_started = asyncio.Event()
        backend_started = asyncio.Event()
        release = asyncio.Event()
        http = _CloseOwner(
            "http_close",
            events,
            started=http_started,
            release=release,
        )
        backend = _CloseOwner(
            "backend_close",
            events,
            started=backend_started,
        )
        runtime = _acquired_runtime(http, _EndpointOwner(events), backend)

        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(http_started.wait(), backend_started.wait())
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        await runtime.aclose()
        self.assertEqual((http.close_calls, backend.close_calls), (1, 1))


def _acquired_runtime(
    http: object,
    endpoints: _EndpointOwner,
    backend: _CloseOwner,
) -> OpenAIChatGenerationRuntime:
    runtime = OpenAIChatGenerationRuntime()
    with patch(
        f"{_RUNTIME_MODULE}.httpx.AsyncClient",
        return_value=http,
    ):
        runtime.acquire(
            bind_interpreter_endpoints=Mock(return_value=endpoints),
            open_generation_backend=Mock(return_value=backend),
        )
    return runtime


if __name__ == "__main__":
    unittest.main()
