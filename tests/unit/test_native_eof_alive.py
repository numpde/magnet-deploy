"""Retire a real native child after its scientific stream closes early.

The worker and supervisor are real processes; the G01 request is an authored
fixture, not model inference. Short retirement budgets keep the test bounded.
"""

import asyncio
import json
import os
import signal
import unittest
from unittest.mock import patch

from magnet_provider import runner_lifecycle, runner_session
import test_native_crash_boundary as fixture_module


class NativeUnexpectedEofTests(unittest.IsolatedAsyncioTestCase):
    async def test_eof_with_live_child_stops_and_confirms_original_retirement(self):
        worker = fixture_module._WORKER.replace(
            "    if mode == 'hold':\n",
            "    if mode == 'eof_live':\n"
            "        science.shutdown(socket.SHUT_RDWR)\n"
            "        science.close()\n"
            "        (root / (args.operation + '.eof-live')).touch()\n"
            "        while True: time.sleep(0.01)\n"
            "    if mode == 'hold':\n",
        )
        self.assertNotEqual(worker, fixture_module._WORKER)
        with patch.object(fixture_module, '_WORKER', worker), patch.multiple(
            runner_lifecycle, RETIREMENT_SECONDS=3.5, TERMINATE_SECONDS=0.2,
            KILL_SECONDS=1, CLEANUP_SECONDS=1,
        ):
            async with fixture_module._NativeFixture(self, mode='eof_live') as fixture:
                lifecycle, record = await fixture.ready()
                operation = fixture.predict()
                await fixture.wait_for(lambda: (fixture.root / (lifecycle.operation + '.eof-live')).exists())
                os.kill(record['pid'], 0)
                self.assertFalse(operation.done())
                with self.assertRaises(runner_session.RunnerRequestIndeterminate):
                    await asyncio.wait_for(operation, 8)
                self.assertIsNone(lifecycle.original_exit)
                self.assertIsNotNone(lifecycle.retirement)
                self.assertTrue(lifecycle.retirement.scratch_released)
                with self.assertRaises(ProcessLookupError):
                    signal.pidfd_send_signal(fixture.pidfds[0], 0)

    async def test_ready_eof_with_live_child_retires_before_startup_retry(self):
        worker = fixture_module._WORKER.replace(
            "session.send_document(science, {'schema_id': session.READY_SCHEMA_ID})\n",
            "mode = (root / 'mode').read_text()\n"
            "if mode == 'startup_eof_live':\n"
            "    science.shutdown(socket.SHUT_RDWR)\n"
            "    science.close()\n"
            "    (root / (args.operation + '.eof-live')).touch()\n"
            "    while True: time.sleep(0.01)\n"
            "if mode == 'startup-hold':\n"
            "    while True: time.sleep(0.01)\n"
            "session.send_document(science, {'schema_id': session.READY_SCHEMA_ID})\n",
        )
        self.assertNotEqual(worker, fixture_module._WORKER)
        with patch.object(fixture_module, '_WORKER', worker), patch.multiple(
            runner_lifecycle, RETIREMENT_SECONDS=3.5, TERMINATE_SECONDS=0.2,
            KILL_SECONDS=1, CLEANUP_SECONDS=1,
        ):
            async with fixture_module._NativeFixture(self, mode='startup_eof_live') as fixture:
                opening = asyncio.create_task(fixture.owner.ensure_ready())
                fixture.tasks.append(opening)
                await fixture.wait_for(lambda: bool(tuple(fixture.root.glob('*.eof-live'))))
                marker, = fixture.root.glob('*.eof-live')
                operation = marker.name.removesuffix('.eof-live')
                record = json.loads((fixture.root / (operation + '.json')).read_text())
                original = fixture.owner._opening_session
                self.assertEqual(original.operation, operation)
                pidfd = os.pidfd_open(record['pid'])
                fixture.pidfds.append(pidfd)
                os.kill(record['pid'], 0)
                self.assertFalse(opening.done())
                (fixture.root / 'mode').write_text('startup-hold')
                await fixture.wait_for(lambda: original.retirement is not None or opening.done())
                if opening.done():
                    opening.result()
                self.assertIsNone(original.original_exit)
                self.assertTrue(original.retirement.scratch_released)
                with self.assertRaises(ProcessLookupError):
                    signal.pidfd_send_signal(pidfd, 0)
                opening.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(opening, 5)
