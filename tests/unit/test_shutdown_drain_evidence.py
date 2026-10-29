"""A cancelled supervisor retains independently failed work after joining it."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider.provider_supervision import ProcessOperationFailed, run_with_shutdown_drain
from magnet_provider.provider_status import StatusPublishError


def _leaves(error):
    if isinstance(error, BaseExceptionGroup):
        return tuple(item for child in error.exceptions for item in _leaves(child))
    return (error,)


class ShutdownDrainEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_failure_retains_already_finished_operation_failure(self):
        stop = asyncio.Event()
        stop.set()
        operation_failure = ValueError('operation already failed')

        async def operation(_pace):
            raise operation_failure

        status = SimpleNamespace(
            stop_event=stop, publish_stopping=Mock(side_effect=StatusPublishError('status failed')),
            publish_fatal=Mock(),
        )
        with patch('magnet_provider.provider_supervision.ProviderEventLogging.load'):
            with self.assertRaises(BaseExceptionGroup) as caught:
                await run_with_shutdown_drain(
                    operation, pace=AsyncMock(), task_name='already-failed-test',
                    status_board=status, shutdown_drain_timeout=1, force_close=AsyncMock(),
                )
        self.assertIn(operation_failure, _leaves(caught.exception))
        self.assertTrue(any(isinstance(error, ProcessOperationFailed) for error in _leaves(caught.exception)))

    async def test_status_failure_retains_independently_failed_joined_operation(self):
        for close_fails in (False, True):
            with self.subTest(close_fails=close_fails):
                stop, release = asyncio.Event(), asyncio.Event()
                stop.set()
                operation_failure = ValueError('operation failed while stopping')
                close_failure = RuntimeError('force close failed')

                async def operation(_pace):
                    await release.wait()
                    raise operation_failure

                async def force_close():
                    release.set()
                    if close_fails:
                        raise close_failure

                status = SimpleNamespace(
                    stop_event=stop,
                    publish_stopping=Mock(side_effect=StatusPublishError('status failed')),
                    publish_fatal=Mock(),
                )
                with patch('magnet_provider.provider_supervision.ProviderEventLogging.load'):
                    with self.assertRaises(BaseExceptionGroup) as caught:
                        await run_with_shutdown_drain(
                            operation, pace=AsyncMock(), task_name='status-failure-test',
                            status_board=status, shutdown_drain_timeout=1, force_close=force_close,
                        )
                failures = _leaves(caught.exception)
                self.assertTrue(any(isinstance(error, ProcessOperationFailed) for error in failures))
                self.assertIn(operation_failure, failures)
                if close_fails:
                    self.assertIn(close_failure, failures)

    async def test_self_cancelled_operation_retains_its_cleanup_cause(self):
        stop = asyncio.Event()
        stop.set()
        child = asyncio.CancelledError('operation cancelled')
        cause = OSError('operation cleanup failure')

        async def operation(_pace):
            raise child from cause

        status = SimpleNamespace(stop_event=stop, publish_stopping=Mock(), publish_fatal=Mock())
        with patch('magnet_provider.provider_supervision.ProviderEventLogging.load'):
            with self.assertRaises(ProcessOperationFailed) as caught:
                await run_with_shutdown_drain(
                    operation, pace=AsyncMock(), task_name='self-cancelled-operation',
                    status_board=status, shutdown_drain_timeout=1, force_close=AsyncMock(),
                )
        self.assertIs(caught.exception.__cause__, child)
        self.assertIs(child.__cause__, cause)

    async def test_forced_close_and_joined_operation_failures_both_survive(self):
        stop, release = asyncio.Event(), asyncio.Event()
        operation_failure = ValueError('operation failed')
        close_failure = RuntimeError('force close failed')

        async def operation(_pace):
            await release.wait()
            raise operation_failure

        async def force_close():
            release.set()
            raise close_failure

        stop.set()
        with self.assertRaises(BaseExceptionGroup) as caught:
            await run_with_shutdown_drain(
                operation, pace=AsyncMock(), task_name='two-failures-test',
                status_board=SimpleNamespace(stop_event=stop, publish_stopping=lambda: None),
                shutdown_drain_timeout=0.001, force_close=force_close,
            )
        self.assertIn(operation_failure, _leaves(caught.exception))
        self.assertIn(close_failure, _leaves(caught.exception))

    async def test_cancelled_supervisor_retains_child_cancellation_and_cause(self):
        started, release = asyncio.Event(), asyncio.Event()
        cause = OSError('independent cleanup failure')
        child = asyncio.CancelledError('operation cancelled')

        async def operation(_pace):
            started.set()
            await release.wait()
            raise child from cause

        task = asyncio.create_task(run_with_shutdown_drain(
            operation, pace=AsyncMock(), task_name='child-cancellation-test',
            status_board=SimpleNamespace(stop_event=asyncio.Event()),
            shutdown_drain_timeout=1, force_close=AsyncMock(side_effect=release.set),
        ))
        await started.wait()
        task.cancel('observer cancelled')
        with self.assertRaises(BaseExceptionGroup) as caught:
            await task
        self.assertIn(child, _leaves(caught.exception))
        self.assertIs(child.__cause__, cause)
        self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                            and error.args == ('observer cancelled',)
                            for error in _leaves(caught.exception)))

    async def test_cancelled_supervisor_retains_operation_failure_after_close(self):
        started, release, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        failure = RuntimeError('operation failed during cleanup')

        async def operation(_pace):
            started.set()
            await release.wait()
            joined.set()
            raise failure

        task = asyncio.create_task(run_with_shutdown_drain(
            operation, pace=AsyncMock(), task_name='evidence-test',
            status_board=SimpleNamespace(stop_event=asyncio.Event()),
            shutdown_drain_timeout=1, force_close=AsyncMock(side_effect=release.set),
        ))
        await started.wait()
        task.cancel('observer cancelled')
        with self.assertRaises(BaseExceptionGroup) as caught:
            await task
        self.assertTrue(joined.is_set())
        self.assertIn(failure, _leaves(caught.exception))
        self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                            and error.args == ('observer cancelled',)
                            for error in _leaves(caught.exception)))


if __name__ == '__main__':
    unittest.main()
