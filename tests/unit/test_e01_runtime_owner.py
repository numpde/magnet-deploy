from __future__ import annotations

import asyncio
from contextlib import ExitStack
import unittest
from unittest.mock import Mock, patch, sentinel

from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner import E01Runtime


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


class E01RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_unactivated_owners_support_both_cleanup_ports(self) -> None:
        await E01Runtime().interrupt()
        await E01Runtime().aclose()

    def test_activation_wires_and_returns_one_owned_processor(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        loader = Mock(return_value=endpoints)
        with (
            patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.httpx.AsyncClient",
                return_value=sentinel.http,
            ) as open_http,
            patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01RunnerBootOwner",
                return_value=sentinel.runner,
            ) as open_runner,
            patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01AnalysisProcessor",
                return_value=sentinel.processor,
            ) as open_processor,
        ):
            runtime = E01Runtime()
            result = _activate(runtime, loader)

        self.assertIs(result, sentinel.processor)
        open_http.assert_called_once_with(timeout=None, trust_env=False)
        loader.assert_called_once_with(http_client=sentinel.http)
        open_runner.assert_called_once_with(
            socket_path="/run/runner.sock", startup_timeout=3, request_timeout=5
        )
        open_processor.assert_called_once_with(
            interpreter_endpoints=endpoints.endpoints,
            interpretation_timeout_seconds=7,
            generator=sentinel.runner,
        )

    async def test_endpoint_loader_failure_retains_interpreter_http(self) -> None:
        events: list[str] = []
        http = _CloseOwner("http_close", events)
        runtime = E01Runtime()
        with patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.httpx.AsyncClient",
            return_value=http,
        ):
            with self.assertRaisesRegex(ValueError, "endpoints invalid"):
                _activate(runtime, Mock(side_effect=ValueError("endpoints invalid")))

        await runtime.aclose()
        self.assertEqual(events, ["http_close"])

    def test_rejects_repeated_activation(self) -> None:
        runtime = E01Runtime()
        with patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.httpx.AsyncClient"
        ), patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01RunnerBootOwner"
        ), patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01AnalysisProcessor"
        ):
            _activate(runtime, Mock(return_value=_EndpointOwner([])))
            with self.assertRaisesRegex(RuntimeError, "preparation is not available"):
                _activate(runtime, Mock(return_value=_EndpointOwner([])))

    async def test_runner_construction_failure_retains_interpreter_owner(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        runtime = E01Runtime()
        with self.assertRaisesRegex(ValueError, "runner invalid"):
            _prepare_with_runner_failure(runtime, http, endpoints)

        await runtime.aclose()
        self.assertEqual(events, ["release_join", "http_close"])

    async def test_processor_construction_failure_keeps_resources_closable(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        runner = _CloseOwner("runner_close", events)
        runtime = E01Runtime()
        with _patched_resources(http, runner), patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01AnalysisProcessor",
            side_effect=ValueError("processor invalid"),
        ):
            with self.assertRaisesRegex(ValueError, "processor invalid"):
                _activate(runtime, Mock(return_value=endpoints))

        await runtime.aclose()
        self.assertEqual(events[0], "release_join")
        self.assertEqual(set(events[1:]), {"http_close", "runner_close"})

    async def test_graceful_close_attempts_all_children_and_names_failures(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events, fail=True)
        http = _CloseOwner("http_close", events, fail=True)
        runner = _CloseOwner("runner_close", events, fail=True)
        runtime = E01Runtime()
        with _patched_resources(http, runner), patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01AnalysisProcessor"
        ):
            _activate(runtime, Mock(return_value=endpoints))

        with self.assertRaises(AnalysisRuntimeCleanupError) as raised:
            await runtime.aclose()
        self.assertEqual(events[0], "release_join")
        self.assertEqual(set(events[1:]), {"http_close", "runner_close"})
        self.assertEqual(
            raised.exception.operations,
            (
                "interpreter_response_release_join",
                "interpreter_http_close",
                "runner_close",
            ),
        )

    async def test_interrupt_precedes_release_join_and_local_close_is_once(self) -> None:
        events: list[str] = []
        endpoints = _EndpointOwner(events)
        http = _CloseOwner("http_close", events)
        runner = _CloseOwner("runner_close", events)
        runtime = E01Runtime()
        with _patched_resources(http, runner), patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01AnalysisProcessor"
        ):
            _activate(runtime, Mock(return_value=endpoints))

        await runtime.interrupt()
        self.assertNotIn("release_join", events)
        await runtime.aclose()
        self.assertEqual(events[-1], "release_join")
        self.assertEqual((http.close_calls, runner.close_calls), (1, 1))

    async def test_cancelled_close_joins_both_children_once(self) -> None:
        events: list[str] = []
        runtime, http, runner, started, release = _blocked_runtime(events)

        closing = asyncio.create_task(runtime.aclose())
        await asyncio.gather(*(event.wait() for event in started))
        closing.cancel()
        await asyncio.sleep(0)
        closing.cancel()
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        await runtime.aclose()
        self.assertEqual((http.close_calls, runner.close_calls), (1, 1))


def _activate(runtime: E01Runtime, loader: Mock):
    return runtime.activate(
        bind_interpreter_endpoints=loader,
        interpretation_timeout_seconds=7,
        runner_socket_path="/run/runner.sock",
        runner_startup_timeout_seconds=3,
        runner_request_timeout_seconds=5,
    )


def _patched_resources(http: object, runner: object):
    stack = ExitStack()
    stack.enter_context(
        patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.httpx.AsyncClient",
            return_value=http,
        )
    )
    stack.enter_context(
        patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01RunnerBootOwner",
            return_value=runner,
        )
    )
    return stack


def _blocked_runtime(events: list[str]):
    http_started = asyncio.Event()
    runner_started = asyncio.Event()
    release = asyncio.Event()
    http = _CloseOwner(
        "http_close", events, started=http_started, release=release
    )
    runner = _CloseOwner("runner_close", events, started=runner_started)
    runtime = E01Runtime()
    with _patched_resources(http, runner), patch(
        "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01AnalysisProcessor"
    ):
        _activate(runtime, Mock(return_value=_EndpointOwner(events)))
    return runtime, http, runner, (http_started, runner_started), release


def _prepare_with_runner_failure(
    runtime: E01Runtime,
    http: object,
    endpoints: object,
) -> None:
    with patch(
        "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.httpx.AsyncClient",
        return_value=http,
    ), patch(
        "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner.E01RunnerBootOwner",
        side_effect=ValueError("runner invalid"),
    ):
        _activate(runtime, Mock(return_value=endpoints))
