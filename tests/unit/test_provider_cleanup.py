from __future__ import annotations

import asyncio
import signal
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider.provider_events import CleanupFailed, render_provider_event
from magnet_provider.analysis_lane import LaneApis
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
        service = _Service(_FIRST_IDENTITY, "first", events)
        failures = set()
        event_logging = _event_logging()
        retained = await close_server_and_services(
            ((service, _lane_apis(events, "first")),), hello_api=api,
            event_logging=event_logging, failures=failures,
        )
        self.assertEqual(retained, (failure,))
        api.retire.assert_awaited_once_with(owner=api)
        self.assertEqual(events, [
            "first_intake_retire", "first_observation_retire",
            "first_progress_retire", "first_close",
        ])
        self.assertIn((None, None, "hello_api_retire"), failures)
        messages = _event_messages(event_logging)
        self.assertIn('"errno": 13', " ".join(messages))
        self.assertNotIn("private-hello-retirement-marker", " ".join(messages))

    async def test_retires_every_api_before_starting_every_runtime_interrupt(self) -> None:
        events: list[str] = []
        first_started, second_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        first = _Service(
            _FIRST_IDENTITY, "first", events, started=first_started, release=release,
            interrupt_error=RuntimeError("private first failure"),
        )
        second = _Service(
            _SECOND_IDENTITY, "second", events, started=second_started, release=release,
            interrupt_error=RuntimeError("private second failure"),
        )
        event_logging = _event_logging()
        closing = asyncio.create_task(close_server_and_services(
            ((first, _lane_apis(events, "first", fail_intake=True)),
             (second, _lane_apis(events, "second"))),
            event_logging=event_logging, failures=set(), interrupt_runtime=True, hello_api=None,
        ))
        try:
            await asyncio.wait_for(
                asyncio.gather(first_started.wait(), second_started.wait()), timeout=1,
            )
            self.assertEqual(events[:6], [
                "first_intake_retire", "first_observation_retire", "first_progress_retire",
                "second_intake_retire", "second_observation_retire", "second_progress_retire",
            ])
            active_names = {task.get_name() for task in asyncio.all_tasks()}
            self.assertTrue({
                "provider-runtime-cleanup:first", "provider-runtime-cleanup:second",
            } <= active_names)
        finally:
            release.set()
            await closing
        self.assertCountEqual(events[6:], ["first_interrupt", "second_interrupt"])
        emitted = [call.args[0] for call in event_logging.emit.call_args_list]
        self.assertCountEqual([event.operation for event in emitted], [
            "intake_api_retire", "analysis_runtime_close", "analysis_runtime_close",
        ])
        self.assertEqual(emitted[0].implementation_ref, "first")
        self.assertEqual(emitted[0].resource_name, "intake_api")

    async def test_graceful_campaign_closes_without_interrupting_services(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)
        await close_server_and_services(
            ((first, _lane_apis(events, "first")), (second, _lane_apis(events, "second"))),
            event_logging=_event_logging(), failures=set(), hello_api=None,
        )
        self.assertEqual(events[:6], [
            "first_intake_retire", "first_observation_retire", "first_progress_retire",
            "second_intake_retire", "second_observation_retire", "second_progress_retire",
        ])
        self.assertCountEqual(events[6:], ["first_close", "second_close"])

    async def test_reports_every_bounded_runtime_cleanup_operation(self) -> None:
        service = _Service(
            _FIRST_IDENTITY, "first", [],
            close_error=AnalysisRuntimeCleanupError(("runner_session_close", "interpreter_close")),
        )
        event_logging = _event_logging()
        await close_server_and_services(
            ((service, _lane_apis([], "first")),),
            event_logging=event_logging, failures=set(), hello_api=None,
        )
        self.assertCountEqual(_event_messages(event_logging), [
            "provider_event='cleanup_failed'; operation='runner_session_close'; "
            "identity.implementation_ref='first'; identity.analysis_kind_ref='first_analysis'; resource_name='runtime'",
            "provider_event='cleanup_failed'; operation='interpreter_close'; "
            "identity.implementation_ref='first'; identity.analysis_kind_ref='first_analysis'; resource_name='runtime'",
        ])

    async def test_finalizer_retires_apis_and_runtimes_before_removing_signals(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)
        loop = Mock()
        loop.remove_signal_handler.side_effect = lambda handled: events.append(f"signal:{handled.name}")
        event_logging = _event_logging()
        with patch(
            "magnet_provider.provider_cleanup.ProviderEventLogging.load", return_value=event_logging,
        ) as load:
            await finalize_provider(
                ((first, _lane_apis(events, "first")), (second, _lane_apis(events, "second"))),
                loop, (signal.SIGINT, signal.SIGTERM), set(), hello_api=None,
                terminal_handoff=Mock(retire=AsyncMock(side_effect=lambda: events.append("handoff_retire"))),
            )
        self.assertEqual(events[0], "handoff_retire")
        self.assertEqual(events.count("handoff_retire"), 1)
        load.assert_called_once_with()
        self.assertLess(events.index("second_progress_retire"), events.index("first_close"))
        self.assertLess(events.index("second_progress_retire"), events.index("second_close"))
        self.assertLess(max(events.index("first_close"), events.index("second_close")), events.index("signal:SIGTERM"))
        self.assertEqual(events[-2:], ["signal:SIGTERM", "signal:SIGINT"])

    async def test_failed_cleanup_does_not_strand_later_cleanup(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(
            _SECOND_IDENTITY, "second", events, close_error=RuntimeError("private runtime failure"),
        )
        loop, event_logging = Mock(), _event_logging()
        with patch("magnet_provider.provider_cleanup.ProviderEventLogging.load", return_value=event_logging):
            retained = await finalize_provider(
                ((first, _lane_apis(events, "first", fail_intake=True)),
                 (second, _lane_apis(events, "second"))),
                loop, (signal.SIGINT,), set(), hello_api=None, terminal_handoff=Mock(retire=AsyncMock()),
            )
        self.assertEqual(len(retained), 1)
        self.assertIn("first_close", events)
        self.assertIn("second_close", events)
        self.assertIn("second_progress_retire", events)
        loop.remove_signal_handler.assert_called_once_with(signal.SIGINT)
        self.assertCountEqual([call.args[0].operation for call in event_logging.emit.call_args_list], [
            "intake_api_retire", "analysis_runtime_close",
        ])

    async def test_failed_cleanup_reporting_does_not_strand_later_cleanup(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)
        loop, event_logging = Mock(), _event_logging()
        loop.remove_signal_handler.side_effect = lambda handled: events.append(f"signal:{handled.name}")
        reporting_failure = RuntimeError("private event destination")
        event_logging.emit.side_effect = reporting_failure
        failures = set()
        with patch("magnet_provider.provider_cleanup.ProviderEventLogging.load", return_value=event_logging):
            retained = await finalize_provider(
                ((first, _lane_apis(events, "first", fail_intake=True)),
                 (second, _lane_apis(events, "second"))),
                loop, (signal.SIGINT,), failures, hello_api=None, terminal_handoff=Mock(retire=AsyncMock()),
            )
        self.assertEqual(events, [
            "first_intake_retire", "first_observation_retire", "first_progress_retire",
            "second_intake_retire", "second_observation_retire", "second_progress_retire",
            "first_close", "second_close", "signal:SIGINT",
        ])
        self.assertEqual(failures, {("first", "intake_api", "intake_api_retire")})
        event_logging.emit.assert_called_once()
        self.assertEqual(event_logging.emit.call_args.args[0].operation, "intake_api_retire")
        self.assertEqual(len(retained), 1)
        self.assertIs(type(retained[0]), ExceptionGroup)
        self.assertIs(retained[0].exceptions[1], reporting_failure)

    async def test_signal_removal_failure_does_not_strand_later_handlers(self) -> None:
        events: list[signal.Signals] = []
        loop = Mock()
        def remove(handled: signal.Signals) -> None:
            events.append(handled)
            if handled is signal.SIGTERM:
                raise RuntimeError("private signal failure")
        loop.remove_signal_handler.side_effect = remove
        event_logging = _event_logging()
        with patch("magnet_provider.provider_cleanup.ProviderEventLogging.load", return_value=event_logging):
            await finalize_provider(
                (), loop, (signal.SIGINT, signal.SIGTERM), set(),
                hello_api=None, terminal_handoff=Mock(retire=AsyncMock()),
            )
        self.assertEqual(events, [signal.SIGTERM, signal.SIGINT])
        event_logging.emit.assert_called_once_with(CleanupFailed(operation="signal_handler_remove"))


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


class _Api:
    def __init__(self, events, name, *, fail=False):
        self.events, self.name, self.fail = events, name, fail

    async def retire(self, *, owner):
        if owner is not self:
            raise AssertionError("Cleanup changed the API owner")
        self.events.append(f"{self.name}_retire")
        if self.fail:
            raise OSError(13, "private API retirement failure")


def _lane_apis(events, name, *, fail_intake=False):
    return LaneApis(
        _Api(events, f"{name}_intake", fail=fail_intake),
        _Api(events, f"{name}_observation"),
        _Api(events, f"{name}_progress"),
    )


if __name__ == "__main__":
    unittest.main()
