"""Inject a typed native failure to prove interpreter cleanup cannot replace it.

Native exit admission itself is qualified by the real-process boundary tests.
These cases isolate the independent endpoint cleanup task and its ownership.
"""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.runner_session import RunnerSession
from magnet_provider import interpreter
from magnet_provider.runner_session import NativeWorkerExited


class InterpreterCrashCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_primary_escapes_before_endpoint_cleanup_and_retains_exact_task(self):
        runner = RunnerSession('/tmp/unused-native-fixture.sock', role='fixture',
                               expected_lock_identity=(1, 2), startup_seconds=1, retirement_seconds=1)
        self.addCleanup(runner.close)
        primary = NativeWorkerExited(runner, EOFError('protected original I/O'))
        entered, release = asyncio.Event(), asyncio.Event()
        failure = OSError('protected endpoint cleanup')

        async def retire():
            entered.set()
            await release.wait()
            raise failure

        conversation = SimpleNamespace(run=AsyncMock(side_effect=primary), retire=AsyncMock(side_effect=retire))
        context = SimpleNamespace(secrets=(), tools=(), retirement_confirmed=False)
        endpoint = SimpleNamespace(conversation=context)
        with patch.object(interpreter, 'ToolConversation', return_value=conversation):
            operation = asyncio.create_task(interpreter._run_endpoint_conversation(endpoint, [], 'Use a valid tool.', AsyncMock()))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await asyncio.wait({operation}, timeout=0.02)
                self.assertTrue(operation.done(), 'The native failure was held behind independent interpreter cleanup.')
                self.assertIs(operation.exception(), primary)
                self.assertIsInstance(primary.endpoint_cleanup, asyncio.Task)
                self.assertFalse(primary.endpoint_cleanup.done())
                release.set()
                with self.assertRaises(OSError) as caught:
                    await asyncio.shield(primary.endpoint_cleanup)
                self.assertIs(caught.exception, failure)
                conversation.retire.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(operation, return_exceptions=True)

    async def test_ordinary_endpoint_retirement_failure_keeps_existing_classification(self):
        failure = OSError('protected endpoint cleanup')
        conversation = SimpleNamespace(run=AsyncMock(return_value='candidate'), retire=AsyncMock(side_effect=failure))
        context = SimpleNamespace(secrets=(), tools=(), retirement_confirmed=False)
        with patch.object(interpreter, 'ToolConversation', return_value=conversation):
            with self.assertRaises(interpreter.InterpreterRetirementError) as caught:
                await interpreter._run_endpoint_conversation(SimpleNamespace(conversation=context), [], 'Use a valid tool.', AsyncMock())
        self.assertIs(caught.exception.__cause__, failure)
        self.assertNotIn('protected endpoint cleanup', str(caught.exception))
