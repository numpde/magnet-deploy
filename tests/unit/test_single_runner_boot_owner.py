from __future__ import annotations

import asyncio
import inspect
import os
import select
import unittest
from unittest.mock import patch

from magnet_provider.single_runner_boot_owner import SingleRunnerBootOwner
from magnet_provider.runner_session import RunnerRetirementFailed


class _CloseFailure(BaseException):
    pass


class _FakeBoot:
    def __init__(self) -> None:
        self.reusable = True
        self.idle_peer_closed = False
        self.close_calls = 0
        self.operation_started = asyncio.Event()
        self.operation_done = asyncio.Event()
        self.closed = asyncio.Event()
        self.operation_active = False
        self.close_release: asyncio.Event | None = None
        self.reuse_error: BaseException | None = None
        self.close_error: BaseException | None = None

    @property
    def is_reusable(self) -> bool:
        if self.reuse_error is not None:
            raise self.reuse_error
        return self.reusable

    def observe_reusability(self) -> None:
        if self.idle_peer_closed:
            self.reusable = False

    async def aclose(self) -> None:
        self.close_calls += 1
        self.reusable = False
        self.closed.set()
        if self.operation_active:
            await self.operation_done.wait()
        if self.close_release is not None:
            await self.close_release.wait()
        if self.close_error is not None:
            raise self.close_error


class SingleRunnerBootOwnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_during_failed_retirement_keeps_all_failure_evidence(self) -> None:
        boot = _FakeBoot()
        boot.close_release = asyncio.Event()
        cleanup_failure = RuntimeError('authored cleanup failure')
        operation_failure = RuntimeError('authored operation failure')
        boot.close_error = cleanup_failure
        owner = _owner(boot)
        await owner.ensure_ready()

        async def failed_operation(_boot):
            raise operation_failure

        operation = asyncio.create_task(owner.use(failed_operation))
        try:
            await asyncio.wait_for(boot.closed.wait(), 1)
            operation.cancel('authored retirement cancellation')
            await asyncio.sleep(0)
            self.assertFalse(operation.done())
            boot.close_release.set()
            with self.assertRaises(RunnerRetirementFailed) as caught:
                await operation
            def graph(error, seen=None):
                seen = set() if seen is None else seen
                if error is None or id(error) in seen:
                    return []
                seen.add(id(error))
                children = list(error.exceptions) if isinstance(error, BaseExceptionGroup) else []
                return [error] + sum((graph(child, seen) for child in children), []) + graph(error.__cause__, seen)
            evidence = graph(caught.exception)
            self.assertTrue(any(item is operation_failure for item in evidence))
            self.assertTrue(any(item is cleanup_failure for item in evidence))
            self.assertTrue(any(isinstance(item, asyncio.CancelledError)
                                and item.args == ('authored retirement cancellation',) for item in evidence))
            self.assertTrue(caught.exception.cleanup.done())
        finally:
            boot.close_release.set()
            await asyncio.gather(operation, return_exceptions=True)
            try:
                await owner.aclose()
            except RuntimeError:
                pass

    async def test_close_waiter_preserves_cancellation_and_cleanup_failure(self) -> None:
        boot = _FakeBoot()
        boot.close_release = asyncio.Event()
        failure = RuntimeError('authored cleanup failure')
        boot.close_error = failure
        owner = _owner(boot)
        await owner.ensure_ready()
        closing = asyncio.create_task(owner.aclose())
        try:
            await asyncio.wait_for(boot.closed.wait(), 1)
            closing.cancel('authored close cancellation')
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
            boot.close_release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await closing
            self.assertEqual(caught.exception.args, ('authored close cancellation',))
            self.assertIs(caught.exception.__cause__, failure)
            self.assertTrue(owner._close_task.done())
        finally:
            boot.close_release.set()
            await asyncio.gather(closing, return_exceptions=True)

    async def test_cancelled_waiter_retains_grouped_opener_failure(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        child_failure = BaseExceptionGroup('authored opener failure', (SystemExit(17),))

        async def open_failed(**_):
            started.set()
            await release.wait()
            raise child_failure

        owner = SingleRunnerBootOwner(
            resource_key='fixture runner', startup_timeout=2, open_boot=open_failed,
        )
        opening = asyncio.create_task(owner.ensure_ready())
        try:
            await asyncio.wait_for(started.wait(), 1)
            opening.cancel('authored observer cancellation')
            await asyncio.sleep(0)
            self.assertFalse(opening.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await opening
            self.assertEqual(caught.exception.args, ('authored observer cancellation',))
            self.assertIs(caught.exception.__cause__, child_failure)
            self.assertFalse(owner._opening)
            await owner.aclose()
        finally:
            release.set()
            await asyncio.gather(opening, return_exceptions=True)

    async def test_cancelled_waiter_retains_independently_cancelled_opener(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        original_cause = OSError(5, 'authored opener interruption evidence')
        child_cancellation = asyncio.CancelledError('authored child cancellation')

        async def open_cancelled(**_):
            started.set()
            await release.wait()
            raise child_cancellation from original_cause

        owner = SingleRunnerBootOwner(
            resource_key='fixture runner', startup_timeout=2, open_boot=open_cancelled,
        )
        opening = asyncio.create_task(owner.ensure_ready())
        try:
            await asyncio.wait_for(started.wait(), 1)
            opening.cancel('authored observer cancellation')
            await asyncio.sleep(0)
            self.assertFalse(opening.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await opening
            self.assertEqual(caught.exception.args, ('authored observer cancellation',))
            self.assertIs(caught.exception.__cause__, child_cancellation)
            self.assertIs(child_cancellation.__cause__, original_cause)
            self.assertFalse(owner._opening)
            await owner.aclose()
        finally:
            release.set()
            await asyncio.gather(opening, return_exceptions=True)

    async def test_self_cancelled_open_preserves_its_original_cancellation(self) -> None:
        cancellation = asyncio.CancelledError("authored opener cancellation")

        async def open_cancelled(**_):
            raise cancellation

        owner = SingleRunnerBootOwner(
            resource_key="fixture runner", startup_timeout=1, open_boot=open_cancelled,
        )
        with self.assertRaises(asyncio.CancelledError) as caught:
            await owner.ensure_ready()
        self.assertIs(caught.exception, cancellation)
        await owner.aclose()

    async def test_rejected_open_task_submission_closes_unsubmitted_coroutine(self) -> None:
        submitted, originals = [], []
        failure = RuntimeError("authored task submission failure")

        async def open_boot(**_):
            return _FakeBoot()

        def construct(**settings):
            opening = open_boot(**settings)
            originals.append(opening)
            return opening

        def reject(coroutine):
            submitted.append(coroutine)
            raise failure

        owner = SingleRunnerBootOwner(
            resource_key="fixture runner", startup_timeout=1, open_boot=construct,
        )
        with patch("magnet_provider.single_runner_boot_owner.asyncio.create_task", side_effect=reject):
            with self.assertRaises(RuntimeError) as caught:
                await owner.ensure_ready()
        self.assertIs(caught.exception, failure)
        self.assertEqual(inspect.getcoroutinestate(submitted[0]), inspect.CORO_CLOSED)
        self.assertEqual(inspect.getcoroutinestate(originals[0]), inspect.CORO_CLOSED)
        await asyncio.wait_for(owner.aclose(), 1)

    async def test_close_interrupts_active_use_once_and_joins_it(self) -> None:
        boot = _FakeBoot()
        owner = _owner(boot)
        await owner.ensure_ready()
        use = asyncio.create_task(owner.use(_until_closed))
        await boot.operation_started.wait()

        await owner.aclose()
        self.assertEqual(await use, "interrupted")
        self.assertEqual(boot.close_calls, 1)
        await owner.aclose()
        self.assertEqual(boot.close_calls, 1)

    async def test_cancelled_open_closes_a_late_boot(self) -> None:
        boot = _FakeBoot()
        boot.close_release = asyncio.Event()
        started = asyncio.Event()

        async def open_late(
            *,
            startup_deadline: float,
            interrupt_fd: int,
        ) -> _FakeBoot:
            started.set()
            readable, _, _ = await asyncio.to_thread(select.select, [interrupt_fd], [], [], 1)
            if not readable:
                raise AssertionError("opening was not interrupted")
            os.read(interrupt_fd, 1)
            return boot

        owner = SingleRunnerBootOwner[_FakeBoot](
            resource_key="fixture runner",
            startup_timeout=2,
            open_boot=open_late,
        )
        opening = asyncio.create_task(owner.ensure_ready())
        await asyncio.wait_for(started.wait(), 1)
        opening.cancel()
        await asyncio.sleep(0)
        opening.cancel()
        await asyncio.sleep(0)
        self.assertFalse(opening.done())
        boot.close_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await opening
        self.assertEqual(boot.close_calls, 1)
        await owner.aclose()

    async def test_cancelled_open_retains_failed_late_boot_cleanup(self) -> None:
        boot = _FakeBoot()
        close_failure = RuntimeError("authored cleanup failure")
        boot.close_error = close_failure
        started = asyncio.Event()

        async def open_late(*, startup_deadline: float, interrupt_fd: int) -> _FakeBoot:
            started.set()
            readable, _, _ = await asyncio.to_thread(select.select, [interrupt_fd], [], [], 1)
            if not readable:
                raise AssertionError("opening was not interrupted")
            os.read(interrupt_fd, 1)
            return boot

        owner = SingleRunnerBootOwner[_FakeBoot](
            resource_key="fixture runner", startup_timeout=2, open_boot=open_late,
        )
        opening = asyncio.create_task(owner.ensure_ready())
        await asyncio.wait_for(started.wait(), 1)
        opening.cancel("authored outer cancellation")
        with self.assertRaises(RunnerRetirementFailed) as caught:
            await opening

        seen, pending, failures = set(), [caught.exception], []
        while pending:
            error = pending.pop()
            if id(error) in seen:
                continue
            seen.add(id(error))
            failures.append(error)
            if isinstance(error, BaseExceptionGroup):
                pending.extend(error.exceptions)
            if error.__cause__ is not None:
                pending.append(error.__cause__)
            if error.__context__ is not None:
                pending.append(error.__context__)
        self.assertIn(close_failure, failures)
        self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                            and error.args == ("authored outer cancellation",)
                            for error in failures))
        with self.assertRaises(ExceptionGroup) as closed:
            await owner.aclose()
        self.assertEqual(closed.exception.exceptions, (caught.exception, close_failure))

    async def test_reuses_then_replaces_one_boot(self) -> None:
        first = _FakeBoot()
        second = _FakeBoot()
        owner = _owner(first, second)
        try:
            await owner.ensure_ready()
            self.assertEqual(await owner.use(_success), "complete")
            await owner.ensure_ready()
            self.assertEqual(first.close_calls, 0)

            self.assertEqual(await owner.use(_retire), "complete")
            self.assertEqual(first.close_calls, 1)
            await owner.ensure_ready()
            self.assertEqual(await owner.use(_success), "complete")
        finally:
            await owner.aclose()
        self.assertEqual(second.close_calls, 1)

    async def test_exception_retires_attachment(self) -> None:
        boot = _FakeBoot()
        owner = _owner(boot)
        await owner.ensure_ready()
        with self.assertRaisesRegex(RuntimeError, "fixture failure"):
            await owner.use(_failure)
        self.assertEqual(boot.close_calls, 1)
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            await owner.use(_success)
        await owner.aclose()

    async def test_operation_and_retirement_failure_are_both_retained(self) -> None:
        boot = _FakeBoot()
        close_failure = _CloseFailure("close failed")
        boot.close_error = close_failure
        owner = _owner(boot)
        await owner.ensure_ready()
        operation_failure = RuntimeError("fixture failure")

        async def fail(_boot):
            raise operation_failure

        with self.assertRaises(RuntimeError) as stopped:
            await owner.use(fail)
        self.assertIs(type(stopped.exception), RunnerRetirementFailed)
        self.assertIsInstance(stopped.exception.cleanup, asyncio.Task)
        self.assertTrue(stopped.exception.cleanup.done())
        causes = stopped.exception.__cause__
        self.assertIsInstance(causes, BaseExceptionGroup)
        self.assertEqual(causes.exceptions, (operation_failure, close_failure))
        with self.assertRaises(_CloseFailure) as raised:
            await owner.aclose()

        self.assertIs(raised.exception, close_failure)

    async def test_cancelled_operation_with_failed_retirement_is_failed_stop(
        self,
    ) -> None:
        boot = _FakeBoot()
        close_failure = RuntimeError("close failed")
        boot.close_error = close_failure
        owner = _owner(boot)
        started = asyncio.Event()
        release = asyncio.Event()
        await owner.ensure_ready()
        operation = asyncio.create_task(
            owner.use(_blocking(started, release))
        )
        await started.wait()

        operation.cancel()
        with self.assertRaises(RuntimeError) as stopped:
            await operation
        self.assertIs(type(stopped.exception), RunnerRetirementFailed)
        self.assertFalse(operation.cancelled())
        self.assertIsInstance(stopped.exception.cleanup, asyncio.Task)
        self.assertTrue(stopped.exception.cleanup.done())
        causes = stopped.exception.__cause__
        self.assertIsInstance(causes, BaseExceptionGroup)
        self.assertIsInstance(causes.exceptions[0], asyncio.CancelledError)
        self.assertIs(causes.exceptions[1], close_failure)
        with self.assertRaises(RuntimeError) as raised:
            await owner.aclose()

        self.assertIs(raised.exception, close_failure)

    async def test_cancellation_during_detach_does_not_hide_either_failure(self) -> None:
        boot = _FakeBoot()
        boot.close_release = asyncio.Event()
        close_failure = RuntimeError("close failed")
        boot.close_error = close_failure
        owner = _owner(boot)
        await owner.ensure_ready()
        operation_failure = RuntimeError("fixture failure")

        async def fail(_boot):
            raise operation_failure

        operation = asyncio.create_task(owner.use(fail))
        await boot.closed.wait()

        operation.cancel()
        await asyncio.sleep(0)
        boot.close_release.set()
        with self.assertRaises(RuntimeError) as stopped:
            await operation
        self.assertIs(type(stopped.exception), RunnerRetirementFailed)
        self.assertFalse(operation.cancelled())
        self.assertIsInstance(stopped.exception.cleanup, asyncio.Task)
        self.assertTrue(stopped.exception.cleanup.done())
        causes = stopped.exception.__cause__
        self.assertIsInstance(causes, BaseExceptionGroup)
        self.assertIs(causes.exceptions[0], operation_failure)
        retirement = causes.exceptions[1]
        self.assertIsInstance(retirement, BaseExceptionGroup)
        self.assertIsInstance(retirement.exceptions[0], asyncio.CancelledError)
        self.assertIs(retirement.exceptions[1], close_failure)
        with self.assertRaises(RuntimeError) as raised:
            await owner.aclose()

        self.assertIs(raised.exception, close_failure)

    async def test_malformed_reuse_evidence_retires_opened_boot(self) -> None:
        opened = _FakeBoot()
        opened.reuse_error = TypeError("malformed opened boot")
        owner = _owner(opened)
        with self.assertRaisesRegex(TypeError, "malformed opened boot"):
            await owner.ensure_ready()
        self.assertEqual(opened.close_calls, 1)
        await owner.aclose()

    async def test_malformed_reuse_evidence_retires_cached_boot(self) -> None:
        cached = _FakeBoot()
        owner = _owner(cached)
        await owner.ensure_ready()
        cached.reuse_error = TypeError("malformed cached boot")
        with self.assertRaisesRegex(TypeError, "malformed cached boot"):
            await owner.use(_success)
        self.assertEqual(cached.close_calls, 1)
        await owner.aclose()

    async def test_close_defect_does_not_strand_boot_cleanup(self) -> None:
        boot = _FakeBoot()
        boot.close_error = RuntimeError("close failed")
        owner = _owner(boot)
        await owner.ensure_ready()

        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await owner.aclose()

        self.assertTrue(owner.is_closed)
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await owner.aclose()

    async def test_close_cancellation_precedes_retained_close_failure(
        self,
    ) -> None:
        boot = _FakeBoot()
        boot.close_release = asyncio.Event()
        close_failure = RuntimeError("close failed")
        boot.close_error = close_failure
        owner = _owner(boot)
        await owner.ensure_ready()
        closing = asyncio.create_task(owner.aclose())
        await boot.closed.wait()

        closing.cancel()
        await asyncio.sleep(0)
        boot.close_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        with self.assertRaises(RuntimeError) as raised:
            await owner.aclose()

        self.assertIs(raised.exception, close_failure)

    async def test_replaces_an_observably_closed_idle_boot(self) -> None:
        first = _FakeBoot()
        second = _FakeBoot()
        owner = _owner(first, second)
        try:
            await owner.ensure_ready()
            first.idle_peer_closed = True
            await owner.ensure_ready()
            self.assertEqual(first.close_calls, 1)
            self.assertEqual(await owner.use(_success), "complete")
        finally:
            await owner.aclose()

    async def test_rejects_hidden_operation_queue(self) -> None:
        boot = _FakeBoot()
        owner = _owner(boot)
        started = asyncio.Event()
        release = asyncio.Event()
        await owner.ensure_ready()
        operation = asyncio.create_task(owner.use(_blocking(started, release)))
        await started.wait()
        with self.assertRaisesRegex(RuntimeError, "already active"):
            await owner.use(_success)
        release.set()
        await operation
        await owner.aclose()


async def _success(boot: _FakeBoot) -> str:
    return "complete"


def _owner(*boots: _FakeBoot) -> SingleRunnerBootOwner[_FakeBoot]:
    queued = iter(boots)

    async def open_next(**_):
        return next(queued)

    return SingleRunnerBootOwner(
        resource_key="fixture runner",
        startup_timeout=1,
        open_boot=open_next,
    )


async def _failure(boot: _FakeBoot) -> str:
    raise RuntimeError("fixture failure")


async def _retire(boot: _FakeBoot) -> str:
    boot.reusable = False
    return "complete"


async def _until_closed(boot: _FakeBoot) -> str:
    boot.operation_active = True
    boot.operation_started.set()
    try:
        await boot.closed.wait()
        return "interrupted"
    finally:
        boot.operation_active = False
        boot.operation_done.set()


def _blocking(
    started: asyncio.Event,
    release: asyncio.Event,
):
    async def operation(boot: _FakeBoot) -> str:
        started.set()
        await release.wait()
        return "complete"

    return operation
