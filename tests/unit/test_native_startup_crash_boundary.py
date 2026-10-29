"""Observe real pre-READY exits before stopping the original child.

The retry's first scientific failure is authored at its backend port. The
replacement worker and native exit/control message are real installed SDK
processes; no model inference or live API publication is claimed.
"""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider import native_runner_boot_owner as native_owner
from magnet_provider.runner_session import NativeWorkerExited, RunnerTerminalOutcome
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import E01GenerationUnavailable
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import E01UnixRunnerBackend
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import GenerationUnavailable
from magnet_provider_bindings.e_02_ch_nmrexp.unix_runner_backend import UnixRunnerBackend
from magnet_provider_bindings.g_01_nmr_forward.processor import UnixRunnerBackend as G01UnixRunnerBackend
from provider_core.result_verbosity import ResultVerbosity

import test_native_crash_boundary as native_fixture


_STARTUP_WORKER = native_fixture._WORKER.replace(
    "science = socket.socket(fileno=args.session_fd)",
    """mode = (root / 'mode').read_text()
if mode == 'startup-exit':
    os._exit(23)
if mode == 'startup-hold':
    while True:
        time.sleep(0.01)
science = socket.socket(fileno=args.session_fd)""",
)


class NativeStartupCrashTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_ready_exit_escapes_before_its_cleanup_finishes(self):
        with patch.object(native_fixture, '_WORKER', _STARTUP_WORKER):
            async with native_fixture._NativeFixture(self, mode='startup-exit') as fixture:
                entered, release = asyncio.Event(), asyncio.Event()
                retire = native_owner._retire_lifecycle

                async def gated_retire(control, **settings):
                    entered.set()
                    await asyncio.wait_for(release.wait(), 8)
                    return await retire(control, **settings)

                try:
                    with patch.object(native_owner, '_retire_lifecycle', side_effect=gated_retire):
                        opening = asyncio.create_task(fixture.owner.ensure_ready())
                        fixture.tasks.append(opening)
                        await asyncio.wait_for(entered.wait(), 5)
                        await asyncio.wait({opening}, timeout=1)
                        self.assertTrue(opening.done(), 'Observed pre-READY exit was held behind cleanup')
                        failure = opening.exception()
                        self.assertIs(type(failure), NativeWorkerExited)
                        self.assertIs(failure.runner, fixture.owner._opening_session)
                        self.assertEqual(failure.runner.original_exit.returncode, 23)
                        self.assertIs(failure.cleanup, fixture.owner._opening_retirement)
                        self.assertIsInstance(failure.cleanup, asyncio.Task)
                        self.assertFalse(failure.cleanup.done())
                        self.assertEqual(len(tuple(fixture.root.glob('*.json'))), 1)
                        release.set()
                        await asyncio.shield(failure.cleanup)
                        self.assertTrue(failure.runner.retirement.scratch_released)
                finally:
                    release.set()

    async def test_pre_start_readiness_joins_the_original_exit_then_reports_unavailable(self):
        for backend_type, unavailable in ((E01UnixRunnerBackend, E01GenerationUnavailable), (UnixRunnerBackend, GenerationUnavailable), (G01UnixRunnerBackend, None)):
            with self.subTest(backend=backend_type.__name__), patch.object(native_fixture, '_WORKER', _STARTUP_WORKER):
                async with native_fixture._NativeFixture(self, mode='startup-exit') as fixture:
                    backend = backend_type(socket_path=str(fixture.root/'unused.sock'), startup_timeout=5, request_timeout=1)
                    empty_owner, backend._owner = backend._owner, fixture.owner
                    await empty_owner.aclose()
                    entered, release = asyncio.Event(), asyncio.Event()
                    originals = []
                    retire = native_owner._retire_lifecycle

                    async def gated_retire(control, **settings):
                        originals.append(control.session)
                        entered.set()
                        await asyncio.wait_for(release.wait(), 8)
                        return await retire(control, **settings)

                    try:
                        with patch.object(native_owner, '_retire_lifecycle', side_effect=gated_retire):
                            readiness = asyncio.create_task(backend.ensure_ready())
                            fixture.tasks.append(readiness)
                            await asyncio.wait_for(entered.wait(), 5)
                            self.assertFalse(readiness.done())
                            original, = originals
                            self.assertIsNotNone(original.original_exit)
                            self.assertEqual(original.original_exit.returncode, 23)
                            release.set()
                            if unavailable is None:
                                self.assertIs(await asyncio.wait_for(asyncio.shield(readiness), 5), False)
                            else:
                                with self.assertRaises(unavailable):
                                    await asyncio.wait_for(asyncio.shield(readiness), 5)
                            self.assertTrue(original.retirement.scratch_released)
                            self.assertEqual(len(tuple(fixture.root.glob('*.json'))), 1)
                    finally:
                        release.set()

    async def test_post_start_generation_retry_does_not_hide_a_replacement_startup_exit(self):
        for backend_type in (E01UnixRunnerBackend, UnixRunnerBackend):
            with self.subTest(backend=backend_type.__name__), patch.object(native_fixture, '_WORKER', _STARTUP_WORKER):
                async with native_fixture._NativeFixture(self, mode='startup-exit') as fixture:
                    backend = backend_type(socket_path=str(fixture.root/'unused.sock'), startup_timeout=5, request_timeout=1)
                    empty_owner, backend._owner = backend._owner, fixture.owner
                    await empty_owner.aclose()
                    with patch.object(fixture.owner, 'use', new=AsyncMock(return_value=(
                        RunnerTerminalOutcome.EXECUTION_FAILED, {'diagnostic': 'Authored first scientific execution failure'},
                    ))) as use:
                        with self.assertRaises(NativeWorkerExited) as caught:
                            await backend.generate(
                                client_input=None, provider_attempt_key='startup-exit-fixture',
                                result_context={}, maximum_result_bytes=1024, verbosity=ResultVerbosity.MEDIUM,
                            )
                    self.assertEqual(caught.exception.runner.original_exit.returncode, 23)
                    self.assertIs(caught.exception.cleanup, fixture.owner._opening_retirement)
                    await asyncio.shield(caught.exception.cleanup)
                    use.assert_awaited_once()
                    self.assertEqual(len(tuple(fixture.root.glob('*.json'))), 1)

    async def test_requested_startup_cancellation_does_not_create_original_exit(self):
        with patch.object(native_fixture, '_WORKER', _STARTUP_WORKER):
            async with native_fixture._NativeFixture(self, mode='startup-hold') as fixture:
                opening = asyncio.create_task(fixture.owner.ensure_ready())
                fixture.tasks.append(opening)
                await fixture.wait_for(lambda: bool(tuple(fixture.root.glob('*.json'))))
                original = fixture.owner._opening_session
                opening.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(opening, 5)
                self.assertIsNone(original.original_exit)
                self.assertTrue(original.retirement.scratch_released)

    async def test_original_exit_observation_can_finish_after_the_readiness_deadline(self):
        with patch.object(native_fixture, '_WORKER', _STARTUP_WORKER):
            async with native_fixture._NativeFixture(self, mode='startup-exit') as fixture:
                await fixture.wait_for(lambda: (fixture.root/'runner.sock').exists())
                await fixture.owner.aclose()
                fixture.owner = native_owner.NativeRunnerBootOwner(
                    socket_path=str(fixture.root/'runner.sock'), role='g_01_nmr_forward',
                    resource_key='near-deadline native startup', startup_timeout=3,
                    maximum_frame_bytes=native_fixture.session.MAX_FRAME_BYTES,
                    validate_ready=native_fixture.session.validate_ready_document,
                    build_runner=fixture.build_runner,
                )
                observe = native_owner.LifecycleSession.observe_retirement
                admit = native_owner.admit_ready_runner_stream
                ready_deadline = []
                observation_started = []

                def capture_ready_deadline(*args, startup_deadline, **kwargs):
                    ready_deadline.append(startup_deadline)
                    return admit(*args, startup_deadline=startup_deadline, **kwargs)

                def delayed_original_read(session, *, deadline=None):
                    # Delay the original read, not the worker or its exit fact.
                    time.sleep(max(0, ready_deadline[0] + 0.1 - time.monotonic()))
                    observation_started.append(time.monotonic())
                    return observe(session, deadline=deadline)

                with patch.object(native_owner, 'admit_ready_runner_stream', new=capture_ready_deadline), \
                        patch.object(native_owner.LifecycleSession, 'observe_retirement', new=delayed_original_read):
                    with self.assertRaises(NativeWorkerExited) as caught:
                        await asyncio.wait_for(fixture.owner.ensure_ready(), 8)
                    self.assertEqual(caught.exception.runner.original_exit.returncode, 23)
                    await asyncio.shield(caught.exception.cleanup)
                self.assertTrue(caught.exception.runner.retirement.scratch_released)
                self.assertGreater(observation_started[0], ready_deadline[0])
                self.assertEqual(len(tuple(fixture.root.glob('*.json'))), 1)
