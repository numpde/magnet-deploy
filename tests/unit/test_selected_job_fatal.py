"""Selected-job ownership survives a fatal failure in its input operation.

The API is scripted: this proves task and sibling lifetime, not network behavior.
"""

import asyncio
import subprocess
import sys
import textwrap
import unittest


class SelectedJobFatalTests(unittest.IsolatedAsyncioTestCase):
    async def test_fatal_input_failure_is_delivered_before_sibling_is_cancelled(self):
        program = textwrap.dedent('''
            import asyncio, sys
            from types import SimpleNamespace
            from unittest.mock import Mock, patch
            from magnet_provider import controller

            async def check():
                failure = {"SystemExit": SystemExit, "KeyboardInterrupt": KeyboardInterrupt}[sys.argv[1]]("input failure")
                sibling_stopped = asyncio.Event()
                async def sibling():
                    try:
                        await asyncio.Event().wait()
                    finally:
                        sibling_stopped.set()
                async def job_input(*args, **kwargs):
                    raise failure
                generation = SimpleNamespace(analysis_kind_ref="kind", provider_ref="provider")
                lane = SimpleNamespace(authority=SimpleNamespace(generation=generation),
                    configured=SimpleNamespace(policy=object()), identity=object())
                selection = SimpleNamespace(analysis_kind_ref="kind", created_at=object(),
                    input=SimpleNamespace(job_ref="job", input_fingerprint="input"))
                intake = SimpleNamespace(origin="https://example.invalid", job_input=job_input)
                status = SimpleNamespace(stop_event=asyncio.Event())
                other = asyncio.create_task(sibling())
                await asyncio.sleep(0)
                try:
                    with patch.object(controller, 'run_generation_admits', return_value=True), \\
                         patch.object(controller, 'lane_scope', return_value=SimpleNamespace(generation_id="generation")), \\
                         patch.object(controller, 'provider_attempt_key', return_value="key"), \\
                         patch.object(controller.ProviderEventLogging, 'load', return_value=object()), \\
                         patch.object(controller, 'SelectedJobControl', return_value=object()):
                        try:
                            await controller.run_selected_job(selection, lane=lane, intake_api=intake,
                                new_attempt_api=Mock(), new_delivery_client=Mock(),
                                claims=SimpleNamespace(owns_job=lambda *_: False), retain_controller=Mock(),
                                status_board=status, forced_shutdown=asyncio.Event(), pace=Mock())
                        except BaseExceptionGroup as error:
                            assert any(member is failure for member in error.exceptions)
                            assert not sibling_stopped.is_set()
                            print('exact failure delivered before sibling stopped')
                        else:
                            raise AssertionError('selected job did not deliver the original failure')
                finally:
                    other.cancel()
                    await asyncio.gather(other, return_exceptions=True)
            asyncio.run(check())
        ''')
        for kind in ('SystemExit', 'KeyboardInterrupt'):
            with self.subTest(kind=kind):
                child = await asyncio.to_thread(subprocess.run, [sys.executable, '-B', '-c', program, kind],
                    text=True, capture_output=True, timeout=5)
                self.assertEqual(child.returncode, 0, child.stderr)
                self.assertIn('exact failure delivered before sibling stopped', child.stdout)
