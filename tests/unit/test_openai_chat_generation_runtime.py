from __future__ import annotations

import asyncio
import unittest
from unittest.mock import Mock, sentinel

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.openai_chat_generation_runtime import (
    OpenAIChatGenerationRuntime,
)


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
        self.failure = RuntimeError(f"{name} failed")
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
            raise self.failure


class _EndpointOwner(_CloseOwner):
    endpoints = (sentinel.endpoint,)

    def __init__(self, events, *, fail=False, started=None, release=None):
        super().__init__("interpreter_retire", events, fail=fail, started=started, release=release)

    async def retire(self):
        await self.aclose()


class OpenAIChatGenerationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unacquired_owner_supports_both_cleanup_ports(self) -> None:
        await OpenAIChatGenerationRuntime().interrupt()
        await OpenAIChatGenerationRuntime().aclose()

    def test_acquires_interpreter_then_backend(self) -> None:
        events = []
        endpoints = _EndpointOwner(events)
        backend = _CloseOwner("backend_close", events)
        bind = Mock(side_effect=lambda: events.append("bind") or endpoints)
        open_backend = Mock(side_effect=lambda: events.append("backend") or backend)
        result = OpenAIChatGenerationRuntime().acquire(
            bind_interpreter_endpoints=bind, open_generation_backend=open_backend,
        )
        self.assertEqual(result, (endpoints, backend))
        self.assertEqual(events, ["bind", "backend"])
        bind.assert_called_once_with()
        open_backend.assert_called_once_with()

    async def test_interpreter_failure_prevents_backend_construction(self) -> None:
        events = []
        open_backend = Mock()
        runtime = OpenAIChatGenerationRuntime()
        with self.assertRaisesRegex(ValueError, "endpoints invalid"):
            runtime.acquire(
                bind_interpreter_endpoints=Mock(side_effect=ValueError("endpoints invalid")),
                open_generation_backend=open_backend,
            )
        open_backend.assert_not_called()
        await runtime.aclose()
        self.assertEqual(events, [])

    async def test_backend_constructor_failure_retains_interpreter_resources(self) -> None:
        events = []
        endpoints = _EndpointOwner(events)
        runtime = OpenAIChatGenerationRuntime()
        with self.assertRaisesRegex(ValueError, "backend unavailable"):
            runtime.acquire(
                bind_interpreter_endpoints=Mock(return_value=endpoints),
                open_generation_backend=Mock(side_effect=ValueError("backend unavailable")),
            )
        await runtime.aclose()
        self.assertEqual(events, ["interpreter_retire"])
        self.assertEqual(endpoints.close_calls, 1)

    def test_rejects_repeated_acquisition_before_new_effects(self) -> None:
        runtime = OpenAIChatGenerationRuntime()
        second_bind, second_backend = Mock(), Mock()
        runtime.acquire(
            bind_interpreter_endpoints=Mock(return_value=_EndpointOwner([])),
            open_generation_backend=Mock(return_value=_CloseOwner("backend_close", [])),
        )
        with self.assertRaisesRegex(RuntimeError, "is not available"):
            runtime.acquire(bind_interpreter_endpoints=second_bind, open_generation_backend=second_backend)
        second_bind.assert_not_called()
        second_backend.assert_not_called()

    async def test_graceful_close_attempts_all_children_and_names_failures(self) -> None:
        events = []
        endpoints = _EndpointOwner(events, fail=True)
        backend = _CloseOwner("backend_close", events, fail=True)
        runtime = _acquired_runtime(endpoints, backend)
        with self.assertRaises(AnalysisRuntimeCleanupError) as raised:
            await runtime.aclose()
        self.assertCountEqual(events, ["interpreter_retire", "backend_close"])
        self.assertEqual(raised.exception.operations, (
            "interpreter_endpoint_retire", "generation_backend_close",
        ))
        self.assertIsInstance(raised.exception.__cause__, BaseExceptionGroup)
        self.assertEqual(raised.exception.__cause__.exceptions, (endpoints.failure, backend.failure))

    async def test_interrupt_and_close_retire_both_children_once(self) -> None:
        events = []
        endpoints = _EndpointOwner(events)
        backend = _CloseOwner("backend_close", events)
        runtime = _acquired_runtime(endpoints, backend)
        await runtime.interrupt()
        await runtime.aclose()
        self.assertCountEqual(events, ["interpreter_retire", "backend_close"])
        self.assertEqual((endpoints.close_calls, backend.close_calls), (1, 1))

    async def test_backend_and_interpreter_close_start_together(self) -> None:
        events = []
        interpreter_started, backend_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        endpoints = _EndpointOwner(events, started=interpreter_started, release=release)
        backend = _CloseOwner("backend_close", events, started=backend_started, release=release)
        runtime = _acquired_runtime(endpoints, backend)
        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(interpreter_started.wait(), backend_started.wait())
        self.assertFalse(closing.done())
        release.set()
        await closing

    async def test_cancelled_close_joins_both_children_once(self) -> None:
        events = []
        interpreter_started, backend_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        endpoints = _EndpointOwner(events, started=interpreter_started, release=release)
        backend = _CloseOwner("backend_close", events, started=backend_started)
        runtime = _acquired_runtime(endpoints, backend)
        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(interpreter_started.wait(), backend_started.wait())
        closing.cancel("caller cancellation")
        await asyncio.sleep(0)
        closing.cancel()
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError) as raised:
            await closing
        self.assertEqual(raised.exception.args, ("caller cancellation",))
        await runtime.aclose()
        self.assertEqual((endpoints.close_calls, backend.close_calls), (1, 1))


def _acquired_runtime(endpoints, backend):
    runtime = OpenAIChatGenerationRuntime()
    runtime.acquire(
        bind_interpreter_endpoints=Mock(return_value=endpoints),
        open_generation_backend=Mock(return_value=backend),
    )
    return runtime


if __name__ == "__main__":
    unittest.main()
