"""Cancellation must not erase an independent selected-job failure."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.controller import run_selected_job
from magnet_provider.provider_supervision import run_process_operations


def _leaves(error):
    if isinstance(error, BaseExceptionGroup):
        return tuple(item for child in error.exceptions for item in _leaves(child))
    return (error,)


class SelectedJobCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_child_preserves_its_exact_cancellation_and_cause(self):
        stop = asyncio.Event()
        child_cancellation = asyncio.CancelledError('original child cancellation')
        cleanup_failure = OSError(5, 'independent child cleanup')

        async def selected(*args, **kwargs):
            raise child_cancellation from cleanup_failure

        with patch('magnet_provider.controller._run_selected_job', selected):
            with self.assertRaises(asyncio.CancelledError) as caught:
                await run_selected_job(
                    None, lane=None, intake_api=None, new_attempt_api=None,
                    new_delivery_client=None, claims=None, retain_controller=None,
                    status_board=SimpleNamespace(stop_event=stop), forced_shutdown=None, pace=None,
                )

        self.assertIs(caught.exception, child_cancellation)
        self.assertIs(caught.exception.__cause__, cleanup_failure)

    async def test_child_cancellation_retains_an_already_observed_observer_cancellation(self):
        stop, started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        child_cancellation = asyncio.CancelledError('original child cancellation')
        cleanup_failure = OSError(5, 'independent child cleanup')

        async def selected(*args, **kwargs):
            started.set()
            await release.wait()
            raise child_cancellation from cleanup_failure

        with patch('magnet_provider.controller._run_selected_job', selected):
            observer = asyncio.create_task(run_selected_job(
                None, lane=None, intake_api=None, new_attempt_api=None,
                new_delivery_client=None, claims=None, retain_controller=None,
                status_board=SimpleNamespace(stop_event=stop), forced_shutdown=None, pace=None,
            ))
            try:
                await asyncio.wait_for(started.wait(), 1)
                observer.cancel('original observer cancellation')
                await asyncio.wait_for(stop.wait(), 1)
                release.set()
                with self.assertRaises(BaseExceptionGroup) as caught:
                    await observer
            finally:
                release.set()
                await asyncio.gather(observer, return_exceptions=True)

        failures = _leaves(caught.exception)
        self.assertEqual(len(failures), 2)
        self.assertTrue(any(error is child_cancellation for error in failures))
        self.assertIs(child_cancellation.__cause__, cleanup_failure)
        self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                            and error.args == ('original observer cancellation',) for error in failures))

    async def test_simultaneous_observer_and_child_cancellation_both_survive(self):
        stop = asyncio.Event()
        child_cancellation = asyncio.CancelledError('original child cancellation')
        cleanup_failure = OSError(5, 'independent child cleanup')

        async def selected(*args, **kwargs):
            # Queue the observer's real cancellation before shield wakes it for
            # this child's terminal cancellation in the same event-loop turn.
            asyncio.get_running_loop().call_soon(observer.cancel, 'simultaneous observer cancellation')
            raise child_cancellation from cleanup_failure

        with patch('magnet_provider.controller._run_selected_job', selected):
            observer = asyncio.create_task(run_selected_job(
                None, lane=None, intake_api=None, new_attempt_api=None,
                new_delivery_client=None, claims=None, retain_controller=None,
                status_board=SimpleNamespace(stop_event=stop), forced_shutdown=None, pace=None,
            ))
            with self.assertRaises(BaseExceptionGroup) as caught:
                await observer

        failures = _leaves(caught.exception)
        self.assertEqual(observer.cancelling(), 1)
        self.assertEqual(len(failures), 2)
        self.assertTrue(any(error is child_cancellation for error in failures))
        self.assertIs(child_cancellation.__cause__, cleanup_failure)
        self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                            and error.args == ('simultaneous observer cancellation',) for error in failures))

    async def test_cancellation_survives_an_independently_grouped_job_failure(self):
        stop, started = asyncio.Event(), asyncio.Event()
        job_failure = RuntimeError('selected job failed')
        job_cancellation = asyncio.CancelledError('job cancellation')

        async def selected(*args, **kwargs):
            started.set()
            await stop.wait()
            raise BaseExceptionGroup('job failure', (job_cancellation, job_failure))

        with patch('magnet_provider.controller._run_selected_job', selected):
            task = asyncio.create_task(run_selected_job(
                None, lane=None, intake_api=None, new_attempt_api=None,
                new_delivery_client=None, claims=None, retain_controller=None,
                status_board=SimpleNamespace(stop_event=stop), forced_shutdown=None, pace=None,
            ))
            await started.wait()
            task.cancel('observer cancellation')
            with self.assertRaises(BaseExceptionGroup) as caught:
                await task

        failures = _leaves(caught.exception)
        self.assertIn(job_failure, failures)
        self.assertIn(job_cancellation, failures)
        self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                            and error.args == ('observer cancellation',) for error in failures))

    async def test_sibling_failure_does_not_hide_job_failure_during_stop(self):
        stop = asyncio.Event()
        started = asyncio.Event()
        selected_failure = RuntimeError('selected job failed')
        sibling_failure = ValueError('sibling failed')

        async def selected(*args, **kwargs):
            started.set()
            await stop.wait()
            raise selected_failure

        async def sibling():
            await started.wait()
            raise sibling_failure

        async def run_selected():
            return await run_selected_job(
                None, lane=None, intake_api=None, new_attempt_api=None,
                new_delivery_client=None, claims=None, retain_controller=None,
                status_board=SimpleNamespace(stop_event=stop), forced_shutdown=None, pace=None,
            )

        with patch('magnet_provider.controller._run_selected_job', selected):
            with self.assertRaises(BaseExceptionGroup) as caught:
                async with asyncio.TaskGroup() as group:
                    group.create_task(run_selected())
                    group.create_task(sibling())

        failures = _leaves(caught.exception)
        self.assertIn(sibling_failure, failures)
        self.assertIn(selected_failure, failures)

    async def test_process_group_retains_sibling_and_selected_job_failures(self):
        stop = asyncio.Event()
        started = asyncio.Event()
        selected_failure = RuntimeError('selected job failed')
        sibling_failure = ValueError('sibling failed')

        async def selected(*args, **kwargs):
            started.set()
            await stop.wait()
            raise selected_failure

        async def run_selected(_pace):
            return await run_selected_job(
                None, lane=None, intake_api=None, new_attempt_api=None,
                new_delivery_client=None, claims=None, retain_controller=None,
                status_board=SimpleNamespace(stop_event=stop), forced_shutdown=None, pace=None,
            )

        async def sibling(_pace):
            await started.wait()
            raise sibling_failure

        with patch('magnet_provider.controller._run_selected_job', selected):
            with self.assertRaises(BaseExceptionGroup) as caught:
                await run_process_operations(
                    AsyncMock(), operations=(('selected', run_selected), ('sibling', sibling)),
                    stop_event=stop,
                )

        failures = _leaves(caught.exception)
        self.assertIn(sibling_failure, failures)
        self.assertIn(selected_failure, failures)
        self.assertIn(selected_failure, _leaves(caught.exception.exceptions[0]))
