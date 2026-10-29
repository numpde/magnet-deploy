"""A cancelled startup task must join its original blocking operation.

The lock and READY operations use real threads, an interrupt pipe and, for
READY, a real socket pair. The SDK control owner is scripted; this does not
claim native worker retirement or an operating-system child exit.
"""

import asyncio
from concurrent.futures import Future
import os
import socket
import subprocess
import sys
import threading
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider import native_runner_boot_owner as native_owner


class NativeStartupJoinTests(unittest.IsolatedAsyncioTestCase):
    async def test_fatal_thread_failure_preserves_evidence_and_settles_owner(self):
        program = textwrap.dedent('''
            import asyncio, os, sys
            from unittest.mock import Mock
            from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner

            async def check():
                original = {"SystemExit": SystemExit, "KeyboardInterrupt": KeyboardInterrupt}[sys.argv[1]]("original")
                descriptors = []
                owner = NativeRunnerBootOwner(
                    socket_path="/unused", role="fixture", resource_key="fatal fixture",
                    startup_timeout=5, maximum_frame_bytes=1024,
                    validate_ready=Mock(), build_runner=Mock(),
                )
                def fail(deadline, descriptor):
                    descriptors.append(descriptor)
                    raise original
                owner._read_lock_identity = fail
                try:
                    await owner.ensure_ready()
                except BaseExceptionGroup as error:
                    assert error.exceptions == (original,)
                    assert error.exceptions[0] is original
                else:
                    raise AssertionError("startup did not report original failure")
                try:
                    os.fstat(descriptors[0])
                except OSError:
                    pass
                else:
                    raise AssertionError("startup interrupt pipe remained open")
                await owner.aclose()
                print("original failure retained and owner settled")
            asyncio.run(check())
        ''')
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                child = await asyncio.to_thread(
                    subprocess.run, [sys.executable, '-B', '-c', program, kind],
                    text=True, capture_output=True, timeout=5,
                )
                self.assertEqual(child.returncode, 0, child.stderr)
                self.assertIn('original failure retained and owner settled', child.stdout)

    async def test_direct_startup_cancellation_joins_original_lock_thread(self):
        await self._check_gate('lock')

    async def test_direct_startup_cancellation_joins_original_ready_thread(self):
        await self._check_gate('ready')

    async def test_direct_cancellation_joins_ready_despite_interrupt_failure(self):
        await self._check_gate('ready', failing_interrupt=True)

    async def test_outer_cancellation_joins_ready_despite_interrupt_failure(self):
        await self._check_gate('ready', failing_interrupt=True, direct=False)

    async def _check_gate(self, stage, *, failing_interrupt=False, direct=True):
        owner = native_owner.NativeRunnerBootOwner(
            socket_path='/unused', role='fixture', resource_key='startup join fixture',
            startup_timeout=5, maximum_frame_bytes=1024, validate_ready=Mock(), build_runner=Mock(),
        )
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        tasks, descriptors = [], []
        opening_method = owner._open_with_executor
        connection, peer = socket.socketpair()
        self.addCleanup(connection.close)
        self.addCleanup(peer.close)
        setup = Future()
        setup.set_result(None)
        raw = SimpleNamespace(science=connection, original_exit=None, mark_interruption=Mock())
        control = SimpleNamespace(session=raw, setup=setup, connect=AsyncMock(), request_stop=Mock())
        interrupt_error = BaseException('authored interrupt failure')
        if failing_interrupt:
            control.request_stop.side_effect = interrupt_error

        async def capture_open(executor, startup_deadline, interrupt_fd):
            tasks.append(asyncio.current_task())
            descriptors.append(interrupt_fd)
            return await opening_method(executor, startup_deadline, interrupt_fd)

        def held(result):
            entered.set()
            try:
                if not release.wait(5):
                    raise TimeoutError('test did not release the original startup thread')
                if failing_interrupt and not direct:
                    raise InterruptedError('authored startup wakeup')
                return result
            finally:
                finished.set()

        def lock_identity(*_arguments):
            return held((1, 2)) if stage == 'lock' else (1, 2)

        def ready(*_arguments, **_settings):
            return held(connection)

        with (
            patch.object(owner, '_open_with_executor', new=capture_open),
            patch.object(owner, '_read_lock_identity', side_effect=lock_identity),
            patch.object(owner, '_settle_opening', new_callable=AsyncMock),
            patch.object(native_owner, 'LifecycleSession', return_value=raw),
            patch.object(native_owner, 'AsyncRunnerSession', return_value=control),
            patch.object(native_owner, 'admit_ready_runner_stream', side_effect=ready),
        ):
            opening = asyncio.create_task(owner.ensure_ready())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                original, = tasks
                interrupt_fd, = descriptors
                (original if direct else opening).cancel('authored cancellation')
                done, _ = await asyncio.wait({opening}, timeout=0.2)
                try:
                    os.fstat(interrupt_fd)
                    pipe_open = True
                except OSError:
                    pipe_open = False
                self.assertFalse(
                    done,
                    f'{stage} startup returned while its original thread was held; '
                    f'pipe_open={pipe_open}, science_open={connection.fileno() >= 0}',
                )
                self.assertTrue(pipe_open)
                if stage == 'ready':
                    self.assertGreaterEqual(connection.fileno(), 0)
                self.assertFalse(finished.is_set())
                release.set()
                try:
                    await opening
                except BaseException as result:
                    observed = result
                else:
                    self.fail('cancelled startup returned successfully')
                self.assertTrue(finished.is_set())
                if not failing_interrupt:
                    self.assertIsInstance(observed, asyncio.CancelledError)
                    self.assertEqual(observed.args, ('authored cancellation',))
            finally:
                release.set()
                await asyncio.to_thread(finished.wait, 5)
                await asyncio.gather(opening, return_exceptions=True)
                if failing_interrupt:
                    with self.assertRaises(BaseException) as close_error:
                        await owner.aclose()
                    def leaves(error, seen=None):
                        if seen is None:
                            seen = set()
                        if id(error) in seen:
                            return []
                        seen.add(id(error))
                        found = [error]
                        if isinstance(error, BaseExceptionGroup):
                            for member in error.exceptions:
                                found.extend(leaves(member, seen))
                        if error.__cause__ is not None:
                            found.extend(leaves(error.__cause__, seen))
                        if error.__context__ is not None:
                            found.extend(leaves(error.__context__, seen))
                        return found
                    errors = leaves(close_error.exception)
                    self.assertTrue(any(error is interrupt_error for error in errors))
                    self.assertTrue(any(
                        isinstance(error, asyncio.CancelledError)
                        and error.args == ('authored cancellation',)
                        for error in leaves(observed)
                    ), f'caller received {observed!r}; close received {close_error.exception!r}')
                else:
                    await owner.aclose()
