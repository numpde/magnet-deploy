from __future__ import annotations

import asyncio
import signal
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider.provider_events import CleanupFailed, render_provider_event
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_runtime import AnalysisRuntimeCleanupError
from magnet_provider.provider_cleanup import (
    close_server_and_services,
    join_cleanup_task,
    remove_signal_handlers,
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
        failures = {}
        diagnostics = {}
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
        causes = []
        for identity, resource_name, operation, reason in cases:
            cause = RuntimeError(reason)
            causes.append(cause)
            report_cleanup_failure(
                failures,
                cause=cause,
                diagnostics=diagnostics,
                event_logging=event_logging,
                operation=operation,
                reason=reason,
                identity=identity,
                resource_name=resource_name,
            )

        self.assertEqual(
            set(failures),
            {
                ("first", "runtime", "generation_backend_close"),
                ("first", "terminal_store", "generation_backend_close"),
                ("first", "runtime", "interpreter_close"),
                ("second", "runtime", "generation_backend_close"),
            },
        )
        self.assertIs(failures[("first", "runtime", "generation_backend_close")], causes[0])
        self.assertEqual(diagnostics, {})
        self.assertEqual(event_logging.emit.call_count, 4)
        self.assertNotIn(
            "ignored_reason",
            " ".join(
                render_provider_event(call.args[0])
                for call in event_logging.emit.call_args_list
            ),
        )


class ProviderCleanupCampaignTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_hello_attempts_all_resources_before_original_cancellation(self) -> None:
        events = []
        started, release = asyncio.Event(), asyncio.Event()
        cancellation = asyncio.CancelledError()
        api_failure = OSError(13, "private independent intake failure")
        runtime_failure = RuntimeError("private independent runtime failure")
        first = _Service(_FIRST_IDENTITY, "first", events, close_error=runtime_failure)
        second = _Service(_SECOND_IDENTITY, "second", events, started=started, release=release)
        intake = Mock(retire=AsyncMock(side_effect=api_failure))
        hello = Mock(retire=AsyncMock(side_effect=cancellation))
        failures, diagnostics = {}, {}
        closing = asyncio.create_task(close_server_and_services(
            ((first, intake), (second, _intake_api(events, "second"))),
            event_logging=_event_logging(), failures=failures, diagnostics=diagnostics, hello_api=hello,
        ))
        observation = asyncio.create_task(started.wait())
        try:
            await asyncio.wait({closing, observation}, timeout=1, return_when=asyncio.FIRST_COMPLETED)
            self.assertTrue(started.is_set(), "Hello cancellation skipped later resource cleanup.")
            self.assertFalse(closing.done())
        finally:
            release.set()
            observation.cancel()
            await asyncio.gather(observation, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError) as caught:
            await closing
        self.assertIs(caught.exception, cancellation)
        self.assertIs(failures[(None, None, "hello_api_retire")], cancellation)
        self.assertIs(failures[("first", "intake_api", "intake_api_retire")], api_failure)
        self.assertIs(failures[("first", "runtime", "analysis_runtime_close")], runtime_failure)
        self.assertEqual(diagnostics, {})
        intake.retire.assert_awaited_once_with(owner=intake)
        hello.retire.assert_awaited_once_with(owner=hello)

    async def test_runtime_close_failure_is_returned_as_an_unsettled_resource(self) -> None:
        failure = AnalysisRuntimeCleanupError(("runner_session_close",))
        service = _Service(_FIRST_IDENTITY, "first", [], close_error=failure)
        retained = await close_server_and_services(
            ((service, _intake_api([], "first")),), hello_api=None,
            event_logging=_event_logging(), failures={}, diagnostics={},
        )
        self.assertEqual(retained, (failure,))

    async def test_hello_retirement_failure_retains_evidence_and_closes_later_owners(self) -> None:
        events: list[str] = []
        failure = OSError(13, "private-hello-retirement-marker")
        api = Mock(retire=AsyncMock(side_effect=failure))
        service = _Service(_FIRST_IDENTITY, "first", events)
        failures = {}
        diagnostics = {}
        event_logging = _event_logging()
        retained = await close_server_and_services(
            ((service, _intake_api(events, "first")),), hello_api=api,
            event_logging=event_logging, failures=failures, diagnostics=diagnostics,
        )
        self.assertEqual(retained, (failure,))
        api.retire.assert_awaited_once_with(owner=api)
        self.assertEqual(events, ["first_intake_retire", "first_close"])
        self.assertIn((None, None, "hello_api_retire"), failures)
        self.assertIs(failures[(None, None, "hello_api_retire")], failure)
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
            ((first, _intake_api(events, "first", fail_intake=True)),
             (second, _intake_api(events, "second"))),
            event_logging=event_logging, failures={}, diagnostics={}, interrupt_runtime=True, hello_api=None,
        ))
        try:
            await asyncio.wait_for(
                asyncio.gather(first_started.wait(), second_started.wait()), timeout=1,
            )
            self.assertEqual(events[:2], ["first_intake_retire", "second_intake_retire"])
            active_names = {task.get_name() for task in asyncio.all_tasks()}
            self.assertTrue({
                "provider-runtime-cleanup:first", "provider-runtime-cleanup:second",
            } <= active_names)
        finally:
            release.set()
            retained = await closing
        self.assertEqual(len(retained), 3)
        self.assertIs(retained[1], first._interrupt_error)
        self.assertIs(retained[2], second._interrupt_error)
        self.assertCountEqual(events[2:], ["first_interrupt", "second_interrupt"])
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
            ((first, _intake_api(events, "first")), (second, _intake_api(events, "second"))),
            event_logging=_event_logging(), failures={}, diagnostics={}, hello_api=None,
        )
        self.assertEqual(events[:2], ["first_intake_retire", "second_intake_retire"])
        self.assertCountEqual(events[2:], ["first_close", "second_close"])

    async def test_reports_every_bounded_runtime_cleanup_operation(self) -> None:
        service = _Service(
            _FIRST_IDENTITY, "first", [],
            close_error=AnalysisRuntimeCleanupError(("runner_session_close", "interpreter_close")),
        )
        event_logging = _event_logging()
        await close_server_and_services(
            ((service, _intake_api([], "first")),),
            event_logging=event_logging, failures={}, diagnostics={}, hello_api=None,
        )
        self.assertCountEqual(_event_messages(event_logging), [
            "provider_event='cleanup_failed'; operation='runner_session_close'; "
            "identity.implementation_ref='first'; identity.analysis_kind_ref='first_analysis'; resource_name='runtime'",
            "provider_event='cleanup_failed'; operation='interpreter_close'; "
            "identity.implementation_ref='first'; identity.analysis_kind_ref='first_analysis'; resource_name='runtime'",
        ])

    async def test_failed_cleanup_does_not_strand_later_cleanup(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(
            _SECOND_IDENTITY, "second", events, close_error=RuntimeError("private runtime failure"),
        )
        event_logging = _event_logging()
        retained = await close_server_and_services(
            ((first, _intake_api(events, "first", fail_intake=True)),
             (second, _intake_api(events, "second"))),
            event_logging=event_logging, failures={}, diagnostics={}, hello_api=None,
        )
        self.assertEqual(len(retained), 2)
        self.assertIs(retained[1], second._close_error)
        self.assertIn("first_close", events)
        self.assertIn("second_close", events)
        self.assertIn("second_intake_retire", events)
        self.assertCountEqual([call.args[0].operation for call in event_logging.emit.call_args_list], [
            "intake_api_retire", "analysis_runtime_close",
        ])

    async def test_failed_cleanup_reporting_does_not_strand_later_cleanup(self) -> None:
        events: list[str] = []
        first = _Service(_FIRST_IDENTITY, "first", events)
        second = _Service(_SECOND_IDENTITY, "second", events)
        event_logging = _event_logging()
        reporting_failure = RuntimeError("private event destination")
        event_logging.emit.side_effect = reporting_failure
        failures = {}
        diagnostics = {}
        retained = await close_server_and_services(
            ((first, _intake_api(events, "first", fail_intake=True)),
             (second, _intake_api(events, "second"))),
            event_logging=event_logging, failures=failures, diagnostics=diagnostics, hello_api=None,
        )
        self.assertEqual(events, [
            "first_intake_retire", "second_intake_retire", "first_close", "second_close",
        ])
        self.assertEqual(set(failures), {("first", "intake_api", "intake_api_retire")})
        event_logging.emit.assert_called_once()
        self.assertEqual(event_logging.emit.call_args.args[0].operation, "intake_api_retire")
        self.assertEqual(len(retained), 1)
        self.assertIsInstance(retained[0], OSError)
        self.assertIsNot(retained[0], reporting_failure)
        self.assertIs(failures[("first", "intake_api", "intake_api_retire")], retained[0])
        self.assertIs(diagnostics[("first", "intake_api", "intake_api_retire_event")], reporting_failure)

    async def test_first_resource_and_diagnostic_failures_survive_later_cleanup_success(self) -> None:
        first_failure = OSError(13, "private first intake failure")
        later_failure = OSError(5, "private later intake failure")
        sink_failure = RuntimeError("private first reporting failure")
        api = Mock(retire=AsyncMock(side_effect=(first_failure, later_failure, None)))
        service = _Service(_FIRST_IDENTITY, "first", [])
        event_logging = _event_logging()
        event_logging.emit.side_effect = sink_failure
        failures, diagnostics = {}, {}
        retained = []
        for _attempt in range(3):
            retained.append(await close_server_and_services(
                ((service, api),), event_logging=event_logging, failures=failures,
                diagnostics=diagnostics, hello_api=None,
            ))
        self.assertEqual(retained, [(first_failure,), (later_failure,), ()])
        self.assertIs(failures[("first", "intake_api", "intake_api_retire")], first_failure)
        self.assertIs(diagnostics[("first", "intake_api", "intake_api_retire_event")], sink_failure)
        event_logging.emit.assert_called_once()

    def test_signal_removal_failure_does_not_strand_later_handlers(self) -> None:
        events: list[signal.Signals] = []
        loop = Mock()
        failure = RuntimeError("private signal failure")
        def remove(handled: signal.Signals) -> None:
            events.append(handled)
            if handled is signal.SIGTERM:
                raise failure
        loop.remove_signal_handler.side_effect = remove
        event_logging = _event_logging()
        failures = {}
        diagnostics = {}
        remove_signal_handlers(
            loop, (signal.SIGINT, signal.SIGTERM), event_logging=event_logging, failures=failures, diagnostics=diagnostics,
        )
        self.assertEqual(set(failures), {(None, None, "signal_handler_remove")})
        self.assertIs(failures[(None, None, "signal_handler_remove")], failure)
        self.assertEqual(events, [signal.SIGTERM, signal.SIGINT])
        event_logging.emit.assert_called_once_with(CleanupFailed(operation="signal_handler_remove"))

    def test_signal_and_event_failures_are_retained_independently(self) -> None:
        first_failure = OSError(5, "private first signal failure")
        later_failure = OSError(13, "private later signal failure")
        sink_failure = RuntimeError("private signal reporting failure")
        loop = Mock(remove_signal_handler=Mock(side_effect=(first_failure, later_failure)))
        event_logging = _event_logging()
        event_logging.emit.side_effect = sink_failure
        failures, diagnostics = {}, {}
        remove_signal_handlers(
            loop, (signal.SIGINT, signal.SIGTERM), event_logging=event_logging,
            failures=failures, diagnostics=diagnostics,
        )
        self.assertIs(failures[(None, None, "signal_handler_remove")], first_failure)
        self.assertIs(diagnostics[(None, None, "signal_handler_remove_event")], sink_failure)
        self.assertEqual(loop.remove_signal_handler.call_count, 2)
        event_logging.emit.assert_called_once()

    async def test_cancelled_runtime_cleanup_joins_peers_and_preserves_independent_failures(self) -> None:
        events = []
        started, release = asyncio.Event(), asyncio.Event()
        cancellation = asyncio.CancelledError()
        runtime_failure = RuntimeError("private independent runtime failure")
        api_failure = OSError(13, "private independent API failure")
        first = _Service(_FIRST_IDENTITY, "first", events, close_error=cancellation)
        second = _Service(
            _SECOND_IDENTITY, "second", events, started=started, release=release,
            close_error=runtime_failure,
        )
        api = _intake_api(events, "first")
        api.retire = AsyncMock(side_effect=api_failure)
        failures, diagnostics = {}, {}
        closing = asyncio.create_task(close_server_and_services(
            ((first, api), (second, _intake_api(events, "second"))),
            event_logging=_event_logging(), failures=failures, diagnostics=diagnostics, hello_api=None,
        ))
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.assertFalse(closing.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await closing
        self.assertIs(caught.exception, cancellation)
        self.assertIs(failures[("first", "runtime", "analysis_runtime_close")], cancellation)
        self.assertIs(failures[("first", "intake_api", "intake_api_retire")], api_failure)
        self.assertIs(failures[("second", "runtime", "analysis_runtime_close")], runtime_failure)
        self.assertEqual(diagnostics, {})
        original_cause = cancellation.__cause__
        with self.assertRaises(asyncio.CancelledError) as repeated:
            await close_server_and_services(
                ((first, api), (second, _intake_api(events, "second"))),
                event_logging=_event_logging(), failures=failures, diagnostics=diagnostics, hello_api=None,
            )
        self.assertIs(repeated.exception, cancellation)
        self.assertIs(cancellation.__cause__, original_cause)
        self.assertIn("second_close", events)

    async def test_diagnostic_render_failure_does_not_stop_resource_cleanup(self) -> None:
        events = []
        service = _Service(_FIRST_IDENTITY, "first", events)
        api_failure = OSError(13, "private API failure")
        api = Mock(retire=AsyncMock(side_effect=api_failure))
        with patch("magnet_provider.provider_cleanup.core_failure_diagnostic", side_effect=ValueError("private renderer failure")):
            retained = await close_server_and_services(
                ((service, api),), event_logging=_event_logging(), failures={}, diagnostics={}, hello_api=None,
            )
        self.assertEqual(retained, (api_failure,))
        self.assertEqual(events, ["first_close"])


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
        interrupt_error: BaseException | None = None,
        close_error: BaseException | None = None,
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
        if self._started is not None:
            self._started.set()
        if self._release is not None:
            await self._release.wait()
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


def _intake_api(events, name, *, fail_intake=False):
    return _Api(events, f"{name}_intake", fail=fail_intake)


if __name__ == "__main__":
    unittest.main()
