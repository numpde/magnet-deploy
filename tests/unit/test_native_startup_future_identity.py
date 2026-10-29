"""Preserve original lock and READY failures across the startup thread boundary."""

import asyncio
from concurrent.futures import Future
import socket
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider import native_runner_boot_owner as native_owner
from magnet_provider.runner_session import RunnerSessionClosed


class NativeStartupFutureIdentityTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        owner = native_owner.NativeRunnerBootOwner(
            socket_path='/unused', role='fixture', resource_key='startup identity fixture',
            startup_timeout=3, maximum_frame_bytes=1024, validate_ready=Mock(), build_runner=Mock(),
        )
        self.addAsyncCleanup(owner.aclose)
        return owner

    async def test_original_lock_timeout_survives_the_executor_bridge(self):
        owner = self.owner()
        original = TimeoutError('authored lock timeout')
        original.add_note('authored original lock evidence')
        with patch.object(native_owner, '_check_opening_interrupt'), \
                patch.object(owner, '_read_lock_identity', side_effect=original):
            with self.assertRaises(TimeoutError) as caught:
                await owner._open_runner_boot(startup_deadline=time.monotonic() + 3, interrupt_fd=0)
        self.assertIs(caught.exception, original)
        self.assertEqual(caught.exception.__notes__, ['authored original lock evidence'])

    async def test_original_ready_timeout_survives_the_executor_bridge(self):
        owner = self.owner()
        original = TimeoutError('authored READY timeout')
        original.add_note('authored original READY evidence')
        connection, peer = socket.socketpair()
        self.addCleanup(connection.close)
        self.addCleanup(peer.close)
        raw = SimpleNamespace(science=connection, original_exit=None, mark_interruption=Mock())
        setup = Future()
        setup.set_result(None)
        control = SimpleNamespace(session=raw, setup=setup, connect=AsyncMock(), request_stop=Mock())
        try:
            with (
                patch.object(native_owner, '_check_opening_interrupt'),
                patch.object(native_owner.select, 'select', return_value=([], [], [])),
                patch.object(owner, '_read_lock_identity', return_value=(1, 2)),
                patch.object(native_owner, 'LifecycleSession', return_value=raw),
                patch.object(native_owner, 'AsyncRunnerSession', return_value=control),
                patch.object(native_owner, 'admit_ready_runner_stream', side_effect=original),
            ):
                with self.assertRaises(TimeoutError) as caught:
                    await owner._open_runner_boot(startup_deadline=time.monotonic() + 3, interrupt_fd=0)
            self.assertIs(caught.exception, original)
            self.assertEqual(caught.exception.__notes__, ['authored original READY evidence'])
            raw.mark_interruption.assert_called_once()
            control.request_stop.assert_called_once()
            self.assertEqual(connection.fileno(), -1)
        finally:
            # This focused bridge test owns a scripted control port; full
            # lifecycle and cleanup use the real native integration fixtures.
            owner._clear_opening()

    async def test_fatal_ready_observation_stays_inside_opening_task_boundary(self):
        for exception_type in (KeyboardInterrupt, SystemExit):
            with self.subTest(exception=exception_type.__name__):
                owner = self.owner()
                original = exception_type('authored control-reader failure')
                eof = RunnerSessionClosed('authored READY EOF')
                connection, peer = socket.socketpair()
                self.addCleanup(connection.close)
                self.addCleanup(peer.close)
                raw = SimpleNamespace(science=connection, original_exit=None, mark_interruption=Mock())
                setup = Future()
                setup.set_result(None)
                control = SimpleNamespace(session=raw, setup=setup, connect=AsyncMock(),
                    observe_retirement=AsyncMock(side_effect=original), request_stop=Mock())
                try:
                    with (
                        patch.object(native_owner, '_check_opening_interrupt'),
                        patch.object(native_owner.select, 'select', return_value=([], [], [])),
                        patch.object(owner, '_read_lock_identity', return_value=(1, 2)),
                        patch.object(native_owner, 'LifecycleSession', return_value=raw),
                        patch.object(native_owner, 'AsyncRunnerSession', return_value=control),
                        patch.object(native_owner, 'admit_ready_runner_stream', side_effect=eof),
                    ):
                        try:
                            await owner._owner.ensure_ready()
                        except BaseException as outcome:
                            self.assertIsInstance(outcome, BaseExceptionGroup)
                            self.assertIn(original, outcome.exceptions)
                            self.assertIs(original.__context__, eof)
                        else:
                            self.fail('fatal control-reader failure did not propagate')
                finally:
                    owner._clear_opening()

    async def test_fatal_opening_retirement_stays_inside_cleanup_task_boundary(self):
        for exception_type in (KeyboardInterrupt, SystemExit):
            with self.subTest(exception=exception_type.__name__):
                owner = self.owner()
                original = exception_type('authored retirement failure')
                owner._opening_control = object()
                try:
                    with patch.object(native_owner, '_retire_lifecycle', new=AsyncMock(side_effect=original)):
                        task = owner._begin_opening_retirement()
                        self.assertIs(task, owner._opening_retirement)
                        try:
                            await task
                        except BaseException as outcome:
                            self.assertIsInstance(outcome, BaseExceptionGroup)
                            self.assertIn(original, outcome.exceptions)
                        else:
                            self.fail('fatal retirement failure did not propagate')
                finally:
                    owner._clear_opening()

    async def test_ready_fatal_observation_requests_stop_and_retains_failed_cleanup(self):
        owner = self.owner()
        original = SystemExit('authored control-reader failure')
        eof = RunnerSessionClosed('authored READY EOF')
        connection, peer = socket.socketpair()
        self.addCleanup(connection.close)
        self.addCleanup(peer.close)
        raw = SimpleNamespace(science=connection, original_exit=None, retirement=None,
            mark_interruption=Mock(), close=Mock())
        setup = Future()
        setup.set_result(None)
        reader = Future()
        reader.set_exception(original)
        control = SimpleNamespace(session=raw, setup=setup, reader=reader, stop_failure=None,
            retirement_deadline=time.monotonic() + 20, connect=AsyncMock(),
            observe_retirement=AsyncMock(side_effect=original),
            join_retirement=AsyncMock(side_effect=original), request_stop=Mock())
        try:
            with (
                patch.object(native_owner, '_check_opening_interrupt'),
                patch.object(native_owner.select, 'select', return_value=([], [], [])),
                patch.object(owner, '_read_lock_identity', return_value=(1, 2)),
                patch.object(native_owner, 'LifecycleSession', return_value=raw),
                patch.object(native_owner, 'AsyncRunnerSession', return_value=control),
                patch.object(native_owner, 'admit_ready_runner_stream', side_effect=eof),
            ):
                with self.assertRaises(RuntimeError):
                    await owner.ensure_ready()
            control.request_stop.assert_called_once()
            control.join_retirement.assert_awaited_once()
            raw.close.assert_not_called()
            self.assertIs(owner._opening_control, control)
            self.assertTrue(owner._opening_retirement.done())
        finally:
            owner._clear_opening()
