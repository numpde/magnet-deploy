from __future__ import annotations

import asyncio
import os
import select
import threading
import unittest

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
        started = threading.Event()

        def open_late(
            *,
            startup_deadline: float,
            interrupt_fd: int,
        ) -> _FakeBoot:
            started.set()
            readable, _, _ = select.select([interrupt_fd], [], [], 1)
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
        self.assertTrue(await asyncio.to_thread(started.wait, 1))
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
        self.assertEqual(causes.exceptions, (operation_failure, close_failure))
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

    async def test_close_defect_cannot_strand_startup_executor(self) -> None:
        boot = _FakeBoot()
        boot.close_error = RuntimeError("close failed")
        owner = _owner(boot)
        await owner.ensure_ready()

        with self.assertRaisesRegex(RuntimeError, "close failed"):
            await owner.aclose()

        self.assertFalse(
            any(
                thread.name.startswith("fixture runner-startup")
                for thread in threading.enumerate()
            )
        )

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
    return SingleRunnerBootOwner(
        resource_key="fixture runner",
        startup_timeout=1,
        open_boot=lambda **_: next(queued),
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
