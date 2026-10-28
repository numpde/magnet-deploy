from __future__ import annotations

import asyncio
from pathlib import Path
from collections.abc import Awaitable, Callable
import unittest
from unittest.mock import AsyncMock, Mock, patch

import magnet_provider.provider_events as _events
from magnet_provider.provider_status import (
    ProviderStatusBoard,
    StatusPublishError,
    _replace_status,
)
from magnet_provider.provider_pacing import ProviderPace, paced_wait
from magnet_provider.provider_supervision import (
    OperationExitedEarly,
    ProcessOperationFailed,
    run_process_operations,
    run_with_shutdown_drain,
)


ProviderTestOperation = Callable[[ProviderPace], Awaitable[int]]


class ProviderOperationSupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_and_joins_every_operation(self) -> None:
        stop = asyncio.Event()
        all_started = asyncio.Event()
        started: set[str] = set()
        joined: list[str] = []

        def operation(key: str) -> ProviderTestOperation:
            async def run(_pace: ProviderPace) -> int:
                started.add(key)
                if len(started) == 2:
                    all_started.set()
                await stop.wait()
                joined.append(key)
                return 0

            return run

        collection = asyncio.create_task(
            run_process_operations(
                AsyncMock(),
                operations=tuple(
                    (key, operation(key))
                    for key in ("fixture_one", "fixture_two")
                ),
                stop_event=stop,
            )
        )
        try:
            await asyncio.wait_for(all_started.wait(), timeout=1)
            active_names = {task.get_name() for task in asyncio.all_tasks()}
            self.assertTrue(
                {
                    "provider-operation:fixture_one",
                    "provider-operation:fixture_two",
                }
                <= active_names
            )
        finally:
            stop.set()
            result = await _join_test_task(collection)

        self.assertEqual(result, 0)
        self.assertEqual(set(joined), {"fixture_one", "fixture_two"})
        self.assertFalse(
            any(
                task.get_name().startswith("provider-operation:")
                for task in asyncio.all_tasks()
            )
        )

    async def test_rejects_early_exit_after_joining_sibling(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()

        async def exit_early(_pace: ProviderPace) -> int:
            await sibling_started.wait()
            return 0

        with self.assertRaises(OperationExitedEarly):
            await _run_with_blocked_sibling(
                exit_early,
                sibling_started,
                sibling_joined,
            )

        self.assertTrue(sibling_joined.is_set())

    async def test_classifies_self_cancellation_after_joining_sibling(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()

        async def cancel_self(_pace: ProviderPace) -> int:
            await sibling_started.wait()
            task = asyncio.current_task()
            if task is None:
                raise AssertionError("provider operation must have an owned task")
            task.cancel()
            await asyncio.sleep(0)
            raise AssertionError("self-cancelled operation resumed")

        with self.assertRaises(asyncio.CancelledError):
            await _run_with_blocked_sibling(
                cancel_self,
                sibling_started,
                sibling_joined,
            )

        self.assertTrue(sibling_joined.is_set())

    async def test_prior_cancellation_does_not_hide_operation_cancellation(
        self,
    ) -> None:
        stop = asyncio.Event()
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()
        emergency_release = asyncio.Event()

        async def block(_pace: ProviderPace) -> int:
            sibling_started.set()
            try:
                await emergency_release.wait()
            finally:
                sibling_joined.set()
            return 0

        async def cancel_self(_pace: ProviderPace) -> int:
            await sibling_started.wait()
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
            await asyncio.sleep(0)
            raise AssertionError("self-cancelled operation resumed")

        owner = asyncio.current_task()
        assert owner is not None
        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.sleep(0)
        release = asyncio.get_running_loop().call_later(
            1,
            emergency_release.set,
        )
        try:
            with self.assertRaises(asyncio.CancelledError):
                await run_process_operations(
                    AsyncMock(),
                    operations=(("blocking", block), ("trigger", cancel_self)),
                    stop_event=stop,
                )
        finally:
            owner.uncancel()
            release.cancel()
            emergency_release.set()

        self.assertTrue(sibling_joined.is_set())

    async def test_pending_cancellation_starts_no_operation(self) -> None:
        operation_started = asyncio.Event()

        async def operation(_pace: ProviderPace) -> int:
            operation_started.set()
            return 0

        owner = asyncio.current_task()
        assert owner is not None
        owner.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await run_process_operations(
                    AsyncMock(),
                    operations=(("operation", operation),),
                    stop_event=asyncio.Event(),
                )
        finally:
            owner.uncancel()

        self.assertFalse(operation_started.is_set())

    async def test_preserves_raw_failure_after_joining_sibling(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()
        failure = RuntimeError("private operation failure")

        async def fail(_pace: ProviderPace) -> int:
            await sibling_started.wait()
            raise failure

        with self.assertRaises(RuntimeError) as raised:
            await _run_with_blocked_sibling(
                fail,
                sibling_started,
                sibling_joined,
            )

        self.assertIs(raised.exception, failure)
        self.assertTrue(sibling_joined.is_set())

    async def test_preserves_nonzero_result_after_joining_sibling(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()

        async def return_nonzero(_pace: ProviderPace) -> int:
            await sibling_started.wait()
            return 1

        result = await _run_with_blocked_sibling(
            return_nonzero,
            sibling_started,
            sibling_joined,
        )

        self.assertEqual(result, 1)
        self.assertTrue(sibling_joined.is_set())

    async def test_owner_cancellation_propagates_after_joining_operations(self) -> None:
        started = asyncio.Event()
        joined = asyncio.Event()

        async def block(_pace: ProviderPace) -> int:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                joined.set()
            return 0

        collection = asyncio.create_task(
            run_process_operations(
                AsyncMock(),
                operations=(("blocking", block),),
                stop_event=asyncio.Event(),
            )
        )
        await started.wait()
        collection.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await collection
        self.assertTrue(joined.is_set())

    async def test_declared_order_determines_simultaneous_failure_precedence(
        self,
    ) -> None:
        first = RuntimeError("first declared failure")
        second = RuntimeError("second declared failure")
        first_started = asyncio.Event()

        async def fail_first_after_sibling(_pace: ProviderPace) -> int:
            first_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise first

        async def fail_second_first(_pace: ProviderPace) -> int:
            await first_started.wait()
            raise second

        with self.assertRaises(RuntimeError) as raised:
            await run_process_operations(
                AsyncMock(),
                operations=(
                    ("first", fail_first_after_sibling),
                    ("second", fail_second_first),
                ),
                stop_event=asyncio.Event(),
            )

        self.assertIs(raised.exception, first)


class ProviderShutdownSupervisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_completion_has_no_shutdown_side_effects(self) -> None:
        stop = asyncio.Event()
        status = _status_board(stop)
        force_close = AsyncMock()

        async def complete(_pace: ProviderPace) -> int:
            self.assertEqual(
                asyncio.current_task().get_name(), "native-completion-proof"
            )
            return 7

        result = await run_with_shutdown_drain(
            complete,
            pace=AsyncMock(),
            task_name="native-completion-proof",
            status_board=status,
            shutdown_drain_timeout=1,
            force_close=force_close,
        )

        self.assertEqual(result, 7)
        status.publish_stopping.assert_not_called()
        status.publish_fatal.assert_not_called()
        force_close.assert_not_awaited()

    async def test_graceful_stop_publishes_stopping_and_returns_result(self) -> None:
        stop = asyncio.Event()
        stop.set()
        status = _status_board(stop)
        event_logging = _event_logging()

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ) as load:
            result = await run_with_shutdown_drain(
                AsyncMock(return_value=7),
                pace=AsyncMock(),
                task_name="graceful-proof",
                status_board=status,
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        self.assertEqual(result, 7)
        status.publish_stopping.assert_called_once_with()
        load.assert_called_once_with()

    async def test_stopping_status_failure_uses_process_failure_boundary(self) -> None:
        stop = asyncio.Event()
        stop.set()
        status = _status_board(stop)
        status.publish_stopping.side_effect = StatusPublishError
        event_logging = _event_logging()

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ), self.assertRaises(ProcessOperationFailed):
            await run_with_shutdown_drain(
                AsyncMock(return_value=0),
                pace=AsyncMock(),
                task_name="status-failure-proof",
                status_board=status,
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        event_logging.emit.assert_called_once()
        event = event_logging.emit.call_args.args[0]
        self.assertIs(type(event), _events.StatusPublishFailed)
        self.assertIn("StatusPublishError", event.detail)

    async def test_operation_timeout_is_not_reported_as_drain_expiry(self) -> None:
        stop = asyncio.Event()
        stop.set()
        event_logging = _event_logging()

        async def fail(_pace: ProviderPace) -> int:
            raise TimeoutError

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ), self.assertRaises(TimeoutError):
            await run_with_shutdown_drain(
                fail,
                pace=AsyncMock(),
                task_name="timeout-proof",
                status_board=_status_board(stop),
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        event_logging.emit.assert_called_once_with(
            _events.ProviderOperationsFailed()
        )

    async def test_raw_failure_is_preserved_after_fatal_publication(self) -> None:
        stop = asyncio.Event()
        stop.set()
        failure = RuntimeError("private stopped operation failure")
        status = _status_board(stop)
        event_logging = _event_logging()

        async def fail(_pace: ProviderPace) -> int:
            raise failure

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ), self.assertRaises(RuntimeError) as raised:
            await run_with_shutdown_drain(
                fail,
                pace=AsyncMock(),
                task_name="stopped-failure-proof",
                status_board=status,
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        self.assertIs(raised.exception, failure)
        status.publish_stopping.assert_called_once_with()
        status.publish_fatal.assert_called_once_with()
        event_logging.emit.assert_called_once_with(
            _events.ProviderOperationsFailed()
        )

    async def test_reporting_failure_keeps_the_completed_operation_error_in_context(self) -> None:
        failure = ValueError("private operation failure")
        reporting_failure = OSError(5, "private reporting failure")
        event_logging = _event_logging()
        event_logging.emit.side_effect = reporting_failure

        async def fail(_pace):
            raise failure

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load", return_value=event_logging,
        ), self.assertRaises(OSError) as raised:
            await run_with_shutdown_drain(
                fail, pace=AsyncMock(), task_name="failed-report-proof",
                status_board=_status_board(asyncio.Event()),
                shutdown_drain_timeout=1, force_close=AsyncMock(),
            )
        self.assertIs(raised.exception, reporting_failure)
        self.assertIs(reporting_failure.__context__, failure)

    async def test_fatal_status_failure_does_not_replace_operation_failure(self) -> None:
        stop = asyncio.Event()
        stop.set()
        failure = RuntimeError("private stopped operation failure")
        status = _status_board(stop)
        def fail_status():
            with patch("magnet_provider.provider_status.tempfile.mkstemp", side_effect=PermissionError(
                13, "private-status-marker", "/private/status-marker",
            )):
                _replace_status(Path("/private/status-marker"), "unready:fatal")

        status.publish_fatal.side_effect = fail_status
        event_logging = _event_logging()

        async def fail(_pace: ProviderPace) -> int:
            raise failure

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ), self.assertRaises(RuntimeError) as raised:
            await run_with_shutdown_drain(
                fail,
                pace=AsyncMock(),
                task_name="fatal-status-proof",
                status_board=status,
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        self.assertIs(raised.exception, failure)
        emitted = [item.args[0] for item in event_logging.emit.call_args_list]
        self.assertEqual([type(event) for event in emitted], [
            _events.ProviderOperationsFailed, _events.StatusPublishFailed,
        ])
        rendered = _events.render_provider_event(emitted[-1])
        self.assertIn('"errno": 13', rendered)
        self.assertIn("PermissionError", rendered)
        self.assertNotIn("private-status-marker", rendered)
        self.assertNotIn("/private/status-marker", rendered)
        status.publish_fatal.assert_called_once_with()

    async def test_stopped_operation_cancellation_is_classified(self) -> None:
        stop = asyncio.Event()
        stop.set()
        event_logging = _event_logging()

        async def cancel(_pace: ProviderPace) -> int:
            raise asyncio.CancelledError

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ), self.assertRaises(ProcessOperationFailed):
            await run_with_shutdown_drain(
                cancel,
                pace=AsyncMock(),
                task_name="stopped-cancellation-proof",
                status_board=_status_board(stop),
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        event_logging.emit.assert_called_once_with(
            _events.ProviderOperationsFailed()
        )

    async def test_stop_during_waiter_join_still_publishes_stopping(self) -> None:
        stop = asyncio.Event()
        status = _status_board(stop)

        async def succeed(_pace: ProviderPace) -> int:
            return 7

        from magnet_provider import provider_supervision

        real_join = provider_supervision._join_task

        async def join_with_signal(task: asyncio.Task[object]) -> None:
            if task.get_name() == "provider-stop":
                stop.set()
            await real_join(task)

        with patch(
            "magnet_provider.provider_supervision._join_task",
            side_effect=join_with_signal,
        ):
            result = await run_with_shutdown_drain(
                succeed,
                pace=AsyncMock(),
                task_name="completion-race-proof",
                status_board=status,
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        self.assertEqual(result, 7)
        status.publish_stopping.assert_called_once_with()

    async def test_cutoff_joins_before_returning_the_operation_result(self) -> None:
        stop = asyncio.Event()
        stop.set()
        release = asyncio.Event()
        events: list[str] = []
        event_logging = _event_logging()

        async def operation(pace: ProviderPace) -> int:
            self.assertTrue(await pace(None, 1_000))
            events.append("cutoff_observed")
            await release.wait()
            events.append("operation_joined")
            return 0

        async def force_close() -> None:
            events.append("forced_close")
            release.set()

        async def wait_for_cutoff(
            interrupt: asyncio.Event | None, _interval: float
        ) -> bool:
            if interrupt is None:
                raise AssertionError("cutoff-aware pace requires an event")
            await interrupt.wait()
            return True

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=event_logging,
        ):
            result = await run_with_shutdown_drain(
                operation,
                pace=wait_for_cutoff,
                task_name="cutoff-join-proof",
                status_board=_status_board(stop),
                shutdown_drain_timeout=0.001,
                force_close=force_close,
            )

        self.assertEqual(result, 0)
        self.assertEqual(
            events, ["forced_close", "cutoff_observed", "operation_joined"]
        )
        event_logging.emit.assert_called_once_with(
            _events.ShutdownForced()
        )

    async def test_cutoff_preserves_the_original_operation_failure_after_join(self):
        stop, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stop.set()
        failure = RuntimeError("authored operation failure after cutoff")

        async def operation(_pace):
            try:
                await release.wait()
                raise failure
            finally:
                finished.set()

        async def force_close():
            release.set()

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=_event_logging(),
        ), self.assertRaises(RuntimeError) as raised:
            await run_with_shutdown_drain(
                operation, pace=AsyncMock(), task_name="cutoff-native-failure",
                status_board=_status_board(stop), shutdown_drain_timeout=0.001,
                force_close=force_close,
            )
        self.assertIs(raised.exception, failure)
        self.assertTrue(finished.is_set())

    async def test_force_close_failure_is_preserved_after_the_operation_joins(self):
        stop, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stop.set()
        failure = OSError("authored force-close failure")

        async def operation(_pace):
            await release.wait()
            finished.set()
            return 0

        async def force_close():
            release.set()
            raise failure

        with patch(
            "magnet_provider.provider_supervision.ProviderEventLogging.load",
            return_value=_event_logging(),
        ), self.assertRaises(OSError) as raised:
            await run_with_shutdown_drain(
                operation, pace=AsyncMock(), task_name="cutoff-cleanup-failure",
                status_board=_status_board(stop), shutdown_drain_timeout=0.001,
                force_close=force_close,
            )
        self.assertIs(raised.exception, failure)
        self.assertTrue(finished.is_set())

    async def test_owner_cancellation_forces_close_and_joins_operation(self) -> None:
        stop = asyncio.Event()
        started = asyncio.Event()
        release = asyncio.Event()
        completed = asyncio.Event()
        joined = asyncio.Event()
        force_close = AsyncMock(side_effect=release.set)

        async def operation(_pace: ProviderPace) -> int:
            started.set()
            try:
                await release.wait()
                completed.set()
            finally:
                joined.set()
            return 0

        supervising = asyncio.create_task(
            run_with_shutdown_drain(
                operation,
                pace=AsyncMock(),
                task_name="cancelled-supervision-proof",
                status_board=_status_board(stop),
                shutdown_drain_timeout=1,
                force_close=force_close,
            )
        )
        await started.wait()
        supervising.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await supervising

        self.assertTrue(stop.is_set())
        force_close.assert_awaited_once_with()
        self.assertTrue(completed.is_set())
        self.assertTrue(joined.is_set())

    async def test_cancellation_while_joining_waiter_is_not_lost(self) -> None:
        waiter_cancelling = asyncio.Event()
        release_waiter = asyncio.Event()

        class DelayedCancellationEvent(asyncio.Event):
            async def wait(self) -> bool:
                try:
                    return await super().wait()
                except asyncio.CancelledError:
                    waiter_cancelling.set()
                    await release_waiter.wait()
                    raise

        stop = DelayedCancellationEvent()

        async def complete(_pace: ProviderPace) -> int:
            return 7

        force_close = AsyncMock()
        supervising = asyncio.create_task(
            run_with_shutdown_drain(
                complete,
                pace=AsyncMock(),
                task_name="join-cancellation-proof",
                status_board=_status_board(stop),
                shutdown_drain_timeout=1,
                force_close=force_close,
            )
        )
        await waiter_cancelling.wait()
        supervising.cancel()
        release_waiter.set()

        with self.assertRaises(asyncio.CancelledError):
            await supervising

        force_close.assert_not_awaited()

    async def test_prior_cancellation_does_not_reclassify_child_cancellation(
        self,
    ) -> None:
        async def complete(_pace: ProviderPace) -> int:
            return 7

        async def run_after_caught_cancellation() -> int:
            owner = asyncio.current_task()
            if owner is None:
                raise AssertionError("test task must have an owner")
            owner.cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                pass
            return await run_with_shutdown_drain(
                complete,
                pace=AsyncMock(),
                task_name="prior-cancellation-proof",
                status_board=_status_board(asyncio.Event()),
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )

        task = asyncio.create_task(run_after_caught_cancellation())
        self.assertEqual(await task, 7)
        self.assertEqual(task.cancelling(), 1)

    async def test_cancellation_precedes_force_close_failure_after_join(
        self,
    ) -> None:
        operation_released = asyncio.Event()
        operation_waiting_to_finish = asyncio.Event()
        allow_operation_to_finish = asyncio.Event()
        operation_joined = asyncio.Event()
        force_close_started = asyncio.Event()
        force_close_failure = RuntimeError("private force-close failure")

        async def operation(_pace: ProviderPace) -> int:
            try:
                await operation_released.wait()
                operation_waiting_to_finish.set()
                await allow_operation_to_finish.wait()
            finally:
                operation_joined.set()
            return 0

        async def force_close() -> None:
            force_close_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                operation_released.set()
                raise force_close_failure from None

        supervising = asyncio.create_task(
            run_with_shutdown_drain(
                operation,
                pace=AsyncMock(),
                task_name="force-close-cancellation-proof",
                status_board=_status_board(asyncio.Event()),
                shutdown_drain_timeout=1,
                force_close=force_close,
            )
        )
        await asyncio.sleep(0)
        supervising.cancel()
        await force_close_started.wait()
        supervising.cancel()
        await operation_waiting_to_finish.wait()
        self.assertFalse(supervising.done())
        allow_operation_to_finish.set()

        with self.assertRaises(asyncio.CancelledError) as raised:
            await supervising

        self.assertTrue(operation_joined.is_set())
        self.assertIs(raised.exception.__context__, force_close_failure)

    async def test_stopping_is_not_overwritten_by_draining_operation(self) -> None:
        stop = asyncio.Event()
        operation_started = asyncio.Event()
        release = asyncio.Event()
        stopping_published = asyncio.Event()

        published: list[str] = []
        status = ProviderStatusBoard(Mock(), ("fixture",), stop)

        def publish(_status_path: object, value: str) -> None:
            published.append(value)
            if value == "stopping":
                stopping_published.set()

        async def operation(_pace: ProviderPace) -> int:
            operation_started.set()
            await release.wait()
            status.set_analysis_available("fixture", False)
            return 0

        with patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=publish,
        ):
            supervising = asyncio.create_task(
                run_with_shutdown_drain(
                    operation,
                    pace=AsyncMock(),
                    task_name="draining-status-proof",
                    status_board=status,
                    shutdown_drain_timeout=1,
                    force_close=AsyncMock(),
                )
            )
            await operation_started.wait()
            stop.set()
            await stopping_published.wait()
            release.set()
            self.assertEqual(await supervising, 0)

        self.assertEqual(published[-1], "stopping")


class ProviderPacingTests(unittest.IsolatedAsyncioTestCase):
    async def test_delay_only_wait_uses_jittered_interval(self) -> None:
        with patch(
            "magnet_provider.provider_pacing.random.uniform",
            return_value=11.5,
        ) as jitter, patch(
            "magnet_provider.provider_pacing.asyncio.sleep",
            new=AsyncMock(),
        ) as sleep:
            interrupted = await paced_wait(None, 10)

        self.assertFalse(interrupted)
        jitter.assert_called_once_with(8.0, 12.0)
        sleep.assert_awaited_once_with(11.5)

    async def test_event_wait_reports_interruption(self) -> None:
        stop = asyncio.Event()
        stop.set()

        with patch(
            "magnet_provider.provider_pacing.random.uniform",
            return_value=10,
        ):
            self.assertTrue(await paced_wait(stop, 10))

    async def test_event_wait_reports_timeout(self) -> None:
        with patch(
            "magnet_provider.provider_pacing.random.uniform",
            return_value=0,
        ):
            self.assertFalse(await paced_wait(asyncio.Event(), 10))


async def _run_with_blocked_sibling(
    trigger: ProviderTestOperation,
    sibling_started: asyncio.Event,
    sibling_joined: asyncio.Event,
) -> int:
    emergency_release = asyncio.Event()

    async def block(_pace: ProviderPace) -> int:
        sibling_started.set()
        try:
            await emergency_release.wait()
        finally:
            sibling_joined.set()
        return 0

    collection = asyncio.create_task(
        run_process_operations(
            AsyncMock(),
            operations=(("blocking", block), ("trigger", trigger)),
            stop_event=asyncio.Event(),
        )
    )
    try:
        return await _join_test_task(collection)
    finally:
        emergency_release.set()
        if not collection.done():
            await _join_test_task(collection)


async def _join_test_task(task: asyncio.Task[int]) -> int:
    return await asyncio.wait_for(asyncio.shield(task), timeout=1)


def _status_board(stop_event: asyncio.Event) -> Mock:
    return Mock(
        stop_event=stop_event,
        publish_stopping=Mock(),
        publish_fatal=Mock(),
    )


def _event_logging() -> Mock:
    return Mock(emit=Mock())
