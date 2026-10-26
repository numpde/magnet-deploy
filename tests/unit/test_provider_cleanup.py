from __future__ import annotations

import asyncio
import signal
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from magnet_provider.provider_events import CleanupFailed, render_provider_event
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.provider_cleanup import (
    close_server_and_services,
    finalize_provider,
    join_cleanup_task,
    report_cleanup_failure,
)


_FIRST_IDENTITY = AnalysisImplementationIdentity(
    "first", "first_analysis"
)
_SECOND_IDENTITY = AnalysisImplementationIdentity(
    "second", "second_analysis"
)


class ProviderCleanupEvidenceTests(unittest.TestCase):
    def test_deduplicates_by_implementation_resource_and_operation(self) -> None:
        failures = set()
        event_logging = _event_logging()

        cases = (
            (
                _FIRST_IDENTITY,
                "runtime",
                "generation_backend_close",
                "first_reason",
            ),
            (
                _FIRST_IDENTITY,
                "runtime",
                "generation_backend_close",
                "ignored_reason",
            ),
            (
                _FIRST_IDENTITY,
                "terminal_store",
                "generation_backend_close",
                None,
            ),
            (_FIRST_IDENTITY, "runtime", "interpreter_close", None),
            (_SECOND_IDENTITY, "runtime", "generation_backend_close", None),
        )
        for identity, resource_name, operation, reason in cases:
            report_cleanup_failure(
                failures,
                event_logging=event_logging,
                operation=operation,
                reason=reason,
                identity=identity,
                resource_name=resource_name,
            )

        self.assertEqual(
            failures,
            {
                ("first", "runtime", "generation_backend_close"),
                ("first", "terminal_store", "generation_backend_close"),
                ("first", "runtime", "interpreter_close"),
                ("second", "runtime", "generation_backend_close"),
            },
        )
        self.assertEqual(event_logging.emit.call_count, 4)
        self.assertNotIn(
            "ignored_reason",
            " ".join(
                render_provider_event(call.args[0])
                for call in event_logging.emit.call_args_list
            ),
        )


class ProviderCleanupCampaignTests(unittest.IsolatedAsyncioTestCase):
    async def test_hello_retirement_failure_retains_evidence_and_closes_later_owners(self) -> None:
        events: list[str] = []
        failure = OSError(13, "private-hello-retirement-marker")
        api = Mock(retire=AsyncMock(side_effect=failure))
        failures = set()
        event_logging = _event_logging()
        await close_server_and_services(
            _Server(events), (), hello_api=api,
            event_logging=event_logging, failures=failures,
        )
        api.retire.assert_awaited_once_with(owner=api)
        self.assertEqual(events, ["server_close"])
        self.assertIn((None, None, "hello_api_retire"), failures)
        messages = _event_messages(event_logging)
        self.assertIn('"errno": 13', " ".join(messages))
        self.assertNotIn("private-hello-retirement-marker", " ".join(messages))

    async def test_closes_server_before_starting_every_runtime_interrupt(self) -> None:
        events: list[str] = []
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        release = asyncio.Event()
        server = _Server(events, fail=True)
        first = _Service(
            _FIRST_IDENTITY,
            "first",
            events,
            started=first_started,
            release=release,
            interrupt_error=RuntimeError("private first failure"),
        )
        second = _Service(
            _SECOND_IDENTITY,
            "second",
            events,
            started=second_started,
            release=release,
            interrupt_error=RuntimeError("private second failure"),
        )
        event_logging = _event_logging()

        closing = asyncio.create_task(
            close_server_and_services(
                server,
                ((first, _IntakeAPI()), (second, _IntakeAPI()),),
                event_logging=event_logging,
                failures=set(),
                interrupt_runtime=True,
                hello_api=None,
            )
        )
        try:
            await asyncio.wait_for(
                asyncio.gather(first_started.wait(), second_started.wait()),
                timeout=1,
            )
            self.assertEqual(events[0], "server_close")
            active_names = {task.get_name() for task in asyncio.all_tasks()}
            self.assertTrue(
                {
                    "provider-runtime-cleanup:first",
                    "provider-runtime-cleanup:second",
                }
                <= active_names
            )
        finally:
            release.set()
            await closing

        self.assertCountEqual(events[1:], ["first_interrupt", "second_interrupt"])
        self.assertCountEqual(
            _event_messages(event_logging),
            [
                "provider_event='cleanup_failed'; operation='server_http_close'",
                (
                    "provider_event='cleanup_failed'; "
                    "operation='analysis_runtime_close'; "
                    "identity.implementation_ref='first'; "
                    "identity.analysis_kind_ref='first_analysis'; "
                    "resource_name='runtime'"
                ),
                (
                    "provider_event='cleanup_failed'; "
                    "operation='analysis_runtime_close'; "
                    "identity.implementation_ref='second'; "
                    "identity.analysis_kind_ref='second_analysis'; "
                    "resource_name='runtime'"
                ),
            ],
        )

    async def test_graceful_campaign_closes_without_interrupting_services(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)

        await close_server_and_services(
            _Server(events),
            ((first, _IntakeAPI()), (second, _IntakeAPI()),),
            event_logging=_event_logging(),
            failures=set(),
            hello_api=None,
        )

        self.assertEqual(events[0], "server_close")
        self.assertCountEqual(events[1:], ["first_close", "second_close"])

    async def test_reports_every_bounded_runtime_cleanup_operation(self) -> None:
        service = _Service(
            _FIRST_IDENTITY,
            "first",
            [],
            close_error=AnalysisRuntimeCleanupError(
                ("runner_session_close", "interpreter_close")
            ),
        )
        event_logging = _event_logging()

        await close_server_and_services(
            _Server([]),
            ((service, _IntakeAPI()),),
            event_logging=event_logging,
            failures=set(),
            hello_api=None,
        )

        messages = _event_messages(event_logging)
        self.assertCountEqual(
            messages,
            [
                (
                    "provider_event='cleanup_failed'; "
                    "operation='runner_session_close'; "
                    "identity.implementation_ref='first'; "
                    "identity.analysis_kind_ref='first_analysis'; "
                    "resource_name='runtime'"
                ),
                (
                    "provider_event='cleanup_failed'; "
                    "operation='interpreter_close'; "
                    "identity.implementation_ref='first'; "
                    "identity.analysis_kind_ref='first_analysis'; "
                    "resource_name='runtime'"
                ),
            ],
        )

    async def test_finalizer_joins_response_before_removing_signals(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)
        provider_client = Mock()

        async def join_response_cleanup() -> None:
            events.append("response_cleanup")

        provider_client.join_response_cleanup = join_response_cleanup
        loop = Mock()
        loop.remove_signal_handler.side_effect = lambda handled: events.append(
            f"signal:{handled.name}"
        )
        event_logging = _event_logging()

        with patch(
            "magnet_provider.provider_cleanup.ProviderEventLogging.load",
            return_value=event_logging,
        ) as load:
            await finalize_provider(
                _Server(events),
                provider_client,
                ((first, _IntakeAPI()), (second, _IntakeAPI()),),
                loop,
                (signal.SIGINT, signal.SIGTERM),
                set(),
                hello_api=None,
                terminal_handoff=Mock(retire=AsyncMock(side_effect=lambda: events.append("handoff_retire"))),
            )

        self.assertEqual(events[0], "handoff_retire")
        self.assertEqual(events.count("handoff_retire"), 1)
        load.assert_called_once_with()
        runtime_indices = [events.index("first_close"), events.index("second_close")]
        response_index = events.index("response_cleanup")
        self.assertLess(events.index("server_close"), min(runtime_indices))
        self.assertLess(max(runtime_indices), response_index)
        self.assertLess(response_index, events.index("signal:SIGTERM"))
        self.assertEqual(events[-2:], ["signal:SIGTERM", "signal:SIGINT"])

    async def test_failed_cleanup_does_not_strand_later_cleanup(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(
            _SECOND_IDENTITY,
            "second",
            events,
            close_error=RuntimeError("private runtime failure"),
        )
        provider_client = Mock()
        provider_client.join_response_cleanup = AsyncMock(
            side_effect=lambda: events.append("response_cleanup")
        )
        loop = Mock()

        event_logging = _event_logging()
        with patch(
            "magnet_provider.provider_cleanup.ProviderEventLogging.load",
            return_value=event_logging,
        ):
            await finalize_provider(
                _Server(events, fail=True),
                provider_client,
                ((first, _IntakeAPI()), (second, _IntakeAPI()),),
                loop,
                (signal.SIGINT,),
                set(),
                hello_api=None,
                terminal_handoff=Mock(retire=AsyncMock()),
            )

        self.assertIn("response_cleanup", events)
        self.assertIn("first_close", events)
        self.assertIn("second_close", events)
        loop.remove_signal_handler.assert_called_once_with(signal.SIGINT)
        messages = _event_messages(event_logging)
        self.assertIn(
            "provider_event='cleanup_failed'; operation='server_http_close'",
            messages,
        )
        self.assertTrue(
            any("operation='analysis_runtime_close'" in item for item in messages)
        )

    async def test_failed_cleanup_reporting_does_not_strand_later_cleanup(
        self,
    ) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)
        provider_client = Mock()
        provider_client.join_response_cleanup = AsyncMock(
            side_effect=lambda: events.append("response_cleanup")
        )
        loop = Mock()
        loop.remove_signal_handler.side_effect = lambda handled: events.append(
            f"signal:{handled.name}"
        )
        event_logging = _event_logging()
        event_logging.emit.side_effect = RuntimeError("private event destination")
        failures = set()

        with patch(
            "magnet_provider.provider_cleanup.ProviderEventLogging.load",
            return_value=event_logging,
        ):
            await finalize_provider(
                _Server(events, fail=True),
                provider_client,
                ((first, _IntakeAPI()), (second, _IntakeAPI()),),
                loop,
                (signal.SIGINT,),
                failures,
                hello_api=None,
                terminal_handoff=Mock(retire=AsyncMock()),
            )

        self.assertEqual(
            events,
            [
                "server_close",
                "first_close",
                "second_close",
                "response_cleanup",
                "signal:SIGINT",
            ],
        )
        self.assertEqual(failures, {(None, None, "server_http_close")})
        event_logging.emit.assert_called_once_with(
            CleanupFailed(operation="server_http_close")
        )

    async def test_signal_removal_failure_does_not_strand_later_handlers(self) -> None:
        events: list[signal.Signals] = []
        loop = Mock()

        def remove(handled: signal.Signals) -> None:
            events.append(handled)
            if handled is signal.SIGTERM:
                raise RuntimeError("private signal failure")

        loop.remove_signal_handler.side_effect = remove
        event_logging = _event_logging()
        with patch(
            "magnet_provider.provider_cleanup.ProviderEventLogging.load",
            return_value=event_logging,
        ):
            await finalize_provider(
                _Server([]),
                None,
                (),
                loop,
                (signal.SIGINT, signal.SIGTERM),
                set(),
                hello_api=None,
                terminal_handoff=Mock(retire=AsyncMock()),
            )

        self.assertEqual(events, [signal.SIGTERM, signal.SIGINT])
        event_logging.emit.assert_called_once_with(
            CleanupFailed(operation="signal_handler_remove")
        )

    async def test_httpx_close_failure_still_blocks_later_sends(self) -> None:
        transport = _CloseFailingTransport()
        client = httpx.AsyncClient(transport=transport)

        with self.assertRaisesRegex(RuntimeError, "private transport close failure"):
            await client.aclose()

        self.assertTrue(client.is_closed)
        with self.assertRaises(RuntimeError):
            await client.get("https://server-a.invalid/")
        self.assertEqual(transport.requests, 0)


class ProviderCleanupJoinTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_cancellation_is_redelivered_after_child_exit(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def cleanup() -> None:
            started.set()
            await release.wait()
            finished.set()

        child = asyncio.create_task(cleanup())
        await started.wait()
        current = asyncio.current_task()
        self.assertIsNotNone(current)
        loop = asyncio.get_running_loop()
        loop.call_soon(current.cancel)
        loop.call_soon(current.cancel)
        loop.call_later(0.01, release.set)
        try:
            with self.assertRaises(asyncio.CancelledError):
                await join_cleanup_task(child)
            await asyncio.sleep(0)
        finally:
            self.assertEqual(current.cancelling(), 2)
            self.assertEqual(current.uncancel(), 1)
            self.assertEqual(current.uncancel(), 0)

        self.assertTrue(finished.is_set())
        self.assertTrue(child.done())
        self.assertFalse(child.cancelled())

    async def test_caller_cancellation_precedes_child_failure(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def cleanup() -> None:
            started.set()
            await release.wait()
            raise RuntimeError("private cleanup failure")

        child = asyncio.create_task(cleanup())
        await started.wait()
        current = asyncio.current_task()
        self.assertIsNotNone(current)
        asyncio.get_running_loop().call_soon(current.cancel)
        asyncio.get_running_loop().call_later(0.01, release.set)
        try:
            with self.assertRaises(asyncio.CancelledError):
                await join_cleanup_task(child)
        finally:
            self.assertEqual(current.uncancel(), 0)

    async def test_child_failure_propagates_without_caller_cancellation(self) -> None:
        failure = RuntimeError("private cleanup failure")

        async def cleanup() -> None:
            raise failure

        child = asyncio.create_task(cleanup())
        with self.assertRaises(RuntimeError) as raised:
            await join_cleanup_task(child)

        self.assertIs(raised.exception, failure)

    async def test_child_cancellation_propagates_without_caller_cancellation(
        self,
    ) -> None:
        async def cleanup() -> None:
            raise asyncio.CancelledError

        child = asyncio.create_task(cleanup())
        with self.assertRaises(asyncio.CancelledError):
            await join_cleanup_task(child)


class _Server:
    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self._events = events
        self._fail = fail

    async def aclose(self) -> None:
        self._events.append("server_close")
        if self._fail:
            raise RuntimeError("private server close failure")


class _Service:
    def __init__(
        self,
        identity: AnalysisImplementationIdentity,
        name: str,
        events: list[str],
        *,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        interrupt_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.identity = identity
        self._name = name
        self._events = events
        self._started = started
        self._release = release
        self._interrupt_error = interrupt_error
        self._close_error = close_error

    async def interrupt(self) -> None:
        self._events.append(f"{self._name}_interrupt")
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            await self._release.wait()
        if self._interrupt_error is not None:
            raise self._interrupt_error

    async def aclose(self) -> None:
        self._events.append(f"{self._name}_close")
        if self._close_error is not None:
            raise self._close_error

def _event_logging() -> Mock:
    return Mock(emit=Mock())


def _event_messages(event_logging: Mock) -> list[str]:
    return [
        render_provider_event(call.args[0])
        for call in event_logging.emit.call_args_list
    ]


class _CloseFailingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        return httpx.Response(200, request=request)

    async def aclose(self) -> None:
        raise RuntimeError("private transport close failure")


class _IntakeAPI:
    async def retire(self, *, owner):
        if owner is not self:
            raise AssertionError("Cleanup changed the intake API owner")


if __name__ == "__main__":
    unittest.main()
