"""Prove native exit attribution and exact consumer cleanup using installed SDK processes.

The worker speaks real G01 frames but performs no chemistry or model inference.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from provider_core.runner import LOCK_NAME
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider import runner_session
from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner
from magnet_provider_bindings.g_01_nmr_forward.runner import Runner
from magnet_runner_contracts.runner_g_01_nmr_forward import session


_WORKER = """
import argparse, json, os, signal, socket, time
from pathlib import Path
from magnet_runner_contracts.runner_g_01_nmr_forward import session
parser = argparse.ArgumentParser()
parser.add_argument('--fixture-root', required=True)
parser.add_argument('--session-fd', type=int, required=True)
parser.add_argument('--lease-fd', type=int, required=True)
parser.add_argument('--operation', required=True)
args = parser.parse_args()
root = Path(args.fixture_root)
lease = os.fstat(args.lease_fd)
record = {'pid': os.getpid(), 'operation': args.operation,
          'lease': [lease.st_dev, lease.st_ino]}
pending = root / (args.operation + '.pending')
pending.write_text(json.dumps(record))
pending.replace(root / (args.operation + '.json'))
science = socket.socket(fileno=args.session_fd)
session.send_document(science, {'schema_id': session.READY_SCHEMA_ID})
while True:
    request = session.validate_predict_request(session.receive_document(science))
    (root / (args.operation + '.request-' + str(request['request_id']))).touch()
    mode = (root / 'mode').read_text()
    if mode == 'exit':
        os._exit(23)
    if mode == 'dark':
        os.kill(os.getppid(), signal.SIGKILL)
        time.sleep(0.05)
        os._exit(23)
    if mode == 'hold':
        while True:
            time.sleep(0.01)
    while not (root / 'allow-reply').exists():
        time.sleep(0.01)
    session.send_document(science, {
        'schema_id': session.PREDICT_REJECTED_SCHEMA_ID,
        'request_id': request['request_id'],
        'diagnostic': 'Synthetic fixture rejection before scientific execution.',
    })
"""


class _GatedRunner(Runner):
    def __init__(self, connection, *, lifecycle, fixture):
        options = {} if lifecycle is None else {'lifecycle': lifecycle}
        super().__init__(connection, request_timeout=fixture.request_timeout, **options)
        self._fixture = fixture
        self._hold_cleanup = fixture.hold_first_cleanup and not fixture.runners

    async def aclose(self):
        if self._hold_cleanup:
            self._fixture.cleanup_entered.set()
            await self._fixture.allow_cleanup.wait()
        await super().aclose()


class _NativeFixture:
    def __init__(self, test, *, mode, request_timeout=5, hold_first_cleanup=False):
        self.test = test
        self.mode = mode
        self.request_timeout = request_timeout
        self.hold_first_cleanup = hold_first_cleanup
        self.cleanup_entered = asyncio.Event()
        self.allow_cleanup = asyncio.Event()
        self.runners = []
        self.tasks = []
        self.pidfds = []

    async def __aenter__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='native-crash-')
        self.root = Path(self.temporary.name)
        for name in ('scratch', 'status'):
            (self.root / name).mkdir(mode=0o700)
        (self.root / LOCK_NAME).touch(mode=0o600)
        (self.root / 'mode').write_text(self.mode)
        worker = self.root / 'worker.py'
        worker.write_text(_WORKER)
        self.output = (self.root / 'supervisor.log').open('wb')
        self.supervisor = subprocess.Popen([
            sys.executable, '-I', '-B', '-m', 'provider_core.runner',
            '--role', 'g_01_nmr_forward', '--socket', str(self.root / 'runner.sock'),
            '--scratch', str(self.root / 'scratch'),
            '--status-directory', str(self.root / 'status'),
            '--owner-session-lifetime', '--startup-seconds', '2',
            '--terminate-seconds', '0.2', '--kill-seconds', '1', '--cleanup-seconds', '1',
            '--', sys.executable, '-I', '-B', str(worker), '--fixture-root', str(self.root),
        ], stdin=subprocess.DEVNULL, stdout=self.output, stderr=subprocess.STDOUT)
        self.owner = NativeRunnerBootOwner(
            socket_path=str(self.root / 'runner.sock'), role='g_01_nmr_forward',
            resource_key='native crash fixture', startup_timeout=5,
            maximum_frame_bytes=session.MAX_FRAME_BYTES,
            validate_ready=session.validate_ready_document, build_runner=self.build_runner,
        )
        return self

    def build_runner(self, connection, *, lifecycle=None):
        runner = _GatedRunner(connection, lifecycle=lifecycle, fixture=self)
        self.runners.append(runner)
        return runner

    async def ready(self):
        await self.owner.ensure_ready()
        lifecycle = self.owner._owner._boot.lifecycle
        record = json.loads((self.root / (lifecycle.operation + '.json')).read_text())
        self.pidfds.append(os.pidfd_open(record['pid']))
        self.test.assertEqual(record['operation'], lifecycle.operation)
        self.test.assertEqual(tuple(record['lease']), lifecycle.lock_identity)
        return lifecycle, record

    def predict(self):
        task = asyncio.create_task(self.owner.use(
            lambda runner: runner.predict(ForwardInput('CCO', 'CDCl3', 'CDCl3')),
        ))
        self.tasks.append(task)
        return task

    async def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.test.fail('Native fixture did not reach its expected lifecycle fact within five seconds.')
            await asyncio.sleep(0.01)

    async def acquired(self, lifecycle):
        await self.wait_for(lambda: (self.root / (lifecycle.operation + '.request-1')).exists())

    async def __aexit__(self, error_type, error, traceback):
        self.allow_cleanup.set()
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        cleanup = await asyncio.gather(self.owner.aclose(), return_exceptions=True)
        for descriptor in self.pidfds:
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(descriptor)
        if self.supervisor.poll() is None:
            self.supervisor.terminate()
        try:
            await asyncio.to_thread(self.supervisor.wait, 3)
        except subprocess.TimeoutExpired:
            self.supervisor.kill()
            await asyncio.to_thread(self.supervisor.wait, 3)
        self.output.close()
        self.temporary.cleanup()
        if error is None and self.mode != 'dark':
            for result in cleanup:
                if isinstance(result, BaseException):
                    raise result


class NativeCrashBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_operation_retains_original_native_owner_after_actual_retirement(self):
        async with _NativeFixture(self, mode="reply") as fixture:
            first, _ = await fixture.ready()
            called = []
            async def should_not_run(_runner, _lifecycle):
                called.append(True)
            with self.assertRaisesRegex(RuntimeError, "retirement and scratch release"):
                await fixture.owner.use_replacement(first, should_not_run)
            self.assertEqual(called, [])

            async def fail_and_retire(runner, lifecycle):
                self.assertIs(lifecycle, first)
                runner._session.retire()
                return lifecycle

            retained = await fixture.owner.use_with_lifecycle(fail_and_retire)
            self.assertIs(retained, first)
            self.assertIsNotNone(first.retirement)
            self.assertTrue(first.retirement.scratch_released)
            await fixture.owner.ensure_ready()

            async def inspect_replacement(_runner, lifecycle):
                self.assertEqual(lifecycle.role, first.role)
                self.assertEqual(lifecycle.generation, first.generation)
                self.assertEqual(lifecycle.lock_identity, first.lock_identity)
                self.assertNotEqual(lifecycle.operation, first.operation)
                return lifecycle

            replacement = await fixture.owner.use_replacement(first, inspect_replacement)
            self.assertIsNot(replacement, first)

    async def test_supervisor_replacement_refuses_before_scientific_request(self):
        async with _NativeFixture(self, mode="reply") as fixture:
            first, _ = await fixture.ready()
            await fixture.owner.aclose()
            previous = fixture.supervisor
            previous.terminate()
            await asyncio.to_thread(previous.wait, 3)
            fixture.supervisor = subprocess.Popen(
                previous.args, stdin=subprocess.DEVNULL,
                stdout=fixture.output, stderr=subprocess.STDOUT,
            )
            fixture.owner = NativeRunnerBootOwner(
                socket_path=str(fixture.root / "runner.sock"), role="g_01_nmr_forward",
                resource_key="native crash fixture", startup_timeout=5,
                maximum_frame_bytes=session.MAX_FRAME_BYTES,
                validate_ready=session.validate_ready_document, build_runner=fixture.build_runner,
            )
            await fixture.ready()
            called = []
            async def should_not_run(_runner, _lifecycle):
                called.append(True)
            with self.assertRaisesRegex(RuntimeError, "supervisor lifetime"):
                await fixture.owner.use_replacement(first, should_not_run)
            self.assertEqual(called, [])

    async def test_supervisor_restart_changes_generation_even_with_same_lock(self):
        async with _NativeFixture(self, mode='reply') as fixture:
            first, _record = await fixture.ready()
            await fixture.owner.aclose()
            previous = fixture.supervisor
            previous.terminate()
            await asyncio.to_thread(previous.wait, 3)
            fixture.supervisor = subprocess.Popen(
                previous.args, stdin=subprocess.DEVNULL,
                stdout=fixture.output, stderr=subprocess.STDOUT,
            )
            fixture.owner = NativeRunnerBootOwner(
                socket_path=str(fixture.root / 'runner.sock'), role='g_01_nmr_forward',
                resource_key='native crash fixture', startup_timeout=5,
                maximum_frame_bytes=session.MAX_FRAME_BYTES,
                validate_ready=session.validate_ready_document, build_runner=fixture.build_runner,
            )
            second, _record = await fixture.ready()
            self.assertEqual(first.role, second.role)
            self.assertEqual(first.lock_identity, second.lock_identity)
            self.assertNotEqual(first.generation, second.generation)

    async def test_original_exit_escapes_held_cleanup_and_old_join_does_not_close_successor(self):
        async with _NativeFixture(self, mode='exit', hold_first_cleanup=True) as fixture:
            lifetime_a, record_a = await fixture.ready()
            operation_a = fixture.predict()
            await fixture.acquired(lifetime_a)
            await asyncio.wait_for(fixture.cleanup_entered.wait(), 5)
            await asyncio.wait({operation_a}, timeout=1)
            self.assertTrue(operation_a.done(), 'Observed native exit was held behind consumer cleanup.')
            failure = operation_a.exception()
            self.assertIs(type(failure), runner_session.NativeWorkerExited)
            self.assertIs(failure.runner, lifetime_a)
            self.assertIsInstance(failure.cause, runner_session.RunnerSessionClosed)
            self.assertIs(failure.__cause__, failure.cause)
            fact = lifetime_a.original_exit
            self.assertEqual(fact.returncode, 23)
            self.assertEqual(fact.operation, record_a['operation'])
            self.assertEqual(fact.generation, lifetime_a.generation)
            self.assertEqual(fact.role, 'g_01_nmr_forward')
            self.assertIsInstance(failure.cleanup, asyncio.Task)
            self.assertFalse(failure.cleanup.done())
            self.assertEqual(len(fixture.runners), 1)
            fixture.allow_cleanup.set()
            await asyncio.shield(failure.cleanup)
            self.assertTrue(lifetime_a.retirement.scratch_released)

            (fixture.root / 'mode').write_text('reply')
            lifetime_b, record_b = await fixture.ready()
            self.assertEqual(lifetime_b.generation, lifetime_a.generation)
            self.assertEqual(lifetime_b.role, lifetime_a.role)
            self.assertEqual(lifetime_b.lock_identity, lifetime_a.lock_identity)
            self.assertNotEqual(lifetime_b.operation, lifetime_a.operation)
            self.assertNotEqual(record_b['pid'], record_a['pid'])
            operation_b = fixture.predict()
            await fixture.acquired(lifetime_b)
            await asyncio.shield(failure.cleanup)
            self.assertIsNone(lifetime_b.retirement)
            self.assertFalse(operation_b.done())
            (fixture.root / 'allow-reply').touch()
            outcome, _response = await asyncio.wait_for(operation_b, 2)
            self.assertIs(outcome, runner_session.RunnerTerminalOutcome.REQUEST_REJECTED)
            self.assertIsNone(lifetime_b.retirement)
            self.assertIsNone(fixture.supervisor.poll())

    async def test_requested_cancellation_does_not_create_native_crash_fact(self):
        async with _NativeFixture(self, mode='hold') as fixture:
            lifetime, _record = await fixture.ready()
            operation = fixture.predict()
            await fixture.acquired(lifetime)
            operation.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(operation, 5)
            self.assertIsNone(lifetime.original_exit)
            self.assertTrue(lifetime.retirement.scratch_released)

    async def test_response_timeout_does_not_create_native_crash_fact(self):
        async with _NativeFixture(self, mode='hold', request_timeout=0.3) as fixture:
            lifetime, _record = await fixture.ready()
            operation = fixture.predict()
            await fixture.acquired(lifetime)
            with self.assertRaises(runner_session.RunnerRequestIndeterminate):
                await asyncio.wait_for(operation, 5)
            self.assertIsNone(lifetime.original_exit)
            self.assertTrue(lifetime.retirement.scratch_released)

    async def test_dark_supervisor_and_worker_death_does_not_create_native_crash_fact(self):
        async with _NativeFixture(self, mode='dark') as fixture:
            lifetime, _record = await fixture.ready()
            operation = fixture.predict()
            await fixture.acquired(lifetime)
            await asyncio.wait({operation}, timeout=5)
            self.assertTrue(operation.done())
            failure = operation.exception()
            self.assertIsNotNone(failure)
            self.assertNotEqual(type(failure).__name__, 'NativeWorkerExited')
            self.assertIsNone(lifetime.original_exit)
            self.assertIsNone(lifetime.retirement)
            self.assertEqual(await asyncio.to_thread(fixture.supervisor.wait, 2), -signal.SIGKILL)
