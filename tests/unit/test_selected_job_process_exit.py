"""Process-control failures settle siblings without exposing private messages.

Subprocesses inject exceptions; they do not test OS-delivered signals or API I/O.
"""

import asyncio
import subprocess
import sys
import textwrap
import unittest


_PROGRAM = textwrap.dedent('''
    import asyncio, sys
    from types import SimpleNamespace
    from unittest.mock import patch
    from magnet_provider import controller, provider_process, provider_supervision

    async def run_provider(product, path, *, maximum_shutdown_drain_seconds):
        stop = asyncio.Event()
        started = asyncio.Event()
        mode = sys.argv[1]
        if mode in ('integer', 'mixed'):
            failure = SystemExit(7)
        elif mode == 'zero':
            failure = SystemExit(0)
        elif mode == 'system-exit-private':
            failure = SystemExit('PRIVATE_FATAL_MARKER')
        else:
            failure = KeyboardInterrupt('PRIVATE_FATAL_MARKER')

        async def selected(*args, **kwargs):
            await started.wait()
            raise failure
        async def attempt(pace):
            return await controller.run_selected_job(None, lane=None, intake_api=None,
                new_attempt_api=None, new_delivery_client=None, claims=None,
                retain_controller=None, status_board=SimpleNamespace(stop_event=stop),
                forced_shutdown=None, pace=pace)
        async def sibling(pace):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                print('SIBLING_CLEANED', file=sys.stderr, flush=True)
                if mode == 'mixed':
                    raise ValueError('PRIVATE_SIBLING_MARKER')
        async def pace(event, interval):
            return False
        with patch.object(controller, '_run_selected_job', selected):
            return await provider_supervision.run_process_operations(
                pace, operations=(('attempt', attempt), ('sibling', sibling)), stop_event=stop,
            )
    provider_process._run_provider = run_provider
    raise SystemExit(provider_process.main(None, [
        'run', '/unused', '--maximum-shutdown-drain-seconds', '2',
    ]))
''')


class SelectedJobProcessExitTests(unittest.IsolatedAsyncioTestCase):
    async def _run_process(self, mode):
        return await asyncio.to_thread(
            subprocess.run, [sys.executable, '-B', '-c', _PROGRAM, mode],
            text=True, capture_output=True, timeout=8,
        )

    async def test_background_system_exit_is_a_failure_after_sibling_cleanup(self):
        for mode in ('integer', 'zero'):
            with self.subTest(mode=mode):
                child = await self._run_process(mode)
                self.assertIn('SIBLING_CLEANED', child.stderr)
                self.assertEqual(child.returncode, 2, child.stderr)
                self.assertIn('SystemExit', child.stderr)

    async def test_private_fatal_messages_are_not_rendered(self):
        for mode in ('system-exit-private', 'keyboard-interrupt-private'):
            with self.subTest(mode=mode):
                child = await self._run_process(mode)
                self.assertIn('SIBLING_CLEANED', child.stderr)
                self.assertNotEqual(child.returncode, 0)
                self.assertNotIn('PRIVATE_FATAL_MARKER', child.stdout + child.stderr)

    async def test_independent_sibling_failure_remains_visible_without_private_text(self):
        child = await self._run_process('mixed')
        output = child.stdout + child.stderr
        self.assertIn('SIBLING_CLEANED', output)
        self.assertNotEqual(child.returncode, 0)
        self.assertIn('ValueError', output)
        self.assertIn('SystemExit', output)
        self.assertNotIn('PRIVATE_SIBLING_MARKER', output)
