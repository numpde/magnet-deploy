"""Keep native failure identity across independently owned model cleanup."""

import asyncio
import unittest
from unittest.mock import AsyncMock

from magnet_provider.interpreter import InterpreterRetirementError, interpret
from magnet_provider.runner_session import NativeWorkerExited
from magnet_provider.text_provenance import UserProvidedText
from test_shared_interpreter_composition import _Capability, _Endpoints, _model, _reply


class InterpreterCrashCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_primary_escapes_before_endpoint_cleanup(self):
        entered, release = asyncio.Event(), asyncio.Event()
        cleanup_failure = OSError('protected endpoint cleanup')
        native = NativeWorkerExited(object(), EOFError('protected native cause'))
        model = _model(_reply('submit_interpretation', {'value': {'value': 7}, 'verbosity': 'medium'}))

        async def retire():
            entered.set()
            await release.wait()
            raise cleanup_failure

        model.retire = AsyncMock(side_effect=retire)
        endpoints = _Endpoints(model)
        with self.assertRaises(NativeWorkerExited) as caught:
            await interpret(
                source_text=UserProvidedText('fixture'), capability=_Capability(), endpoints=endpoints,
                interpretation_timeout_seconds=30, report_endpoint_failure=lambda event: None,
                retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                admit_interpretation=AsyncMock(side_effect=native),
            )
        self.assertIs(caught.exception, native)
        self.assertIsInstance(native.endpoint_cleanup, asyncio.Task)
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse(native.endpoint_cleanup.done())
            release.set()
            with self.assertRaises(BaseExceptionGroup) as cleanup:
                await native.endpoint_cleanup
            self.assertNotIn('protected endpoint cleanup', str(cleanup.exception))
            self.assertFalse(endpoints.released)
        finally:
            release.set()
            await asyncio.gather(native.endpoint_cleanup, return_exceptions=True)

    async def test_accepted_result_is_retained_when_model_retirement_repeatedly_fails(self):
        cleanup_failure = OSError('protected endpoint cleanup')
        model = _model(_reply('submit_interpretation', {'value': {'value': 7}, 'verbosity': 'medium'}))
        model.retire = AsyncMock(side_effect=cleanup_failure)
        endpoints = _Endpoints(model)
        with self.assertRaises(InterpreterRetirementError) as caught:
            await interpret(
                source_text=UserProvidedText('fixture'), capability=_Capability(), endpoints=endpoints,
                interpretation_timeout_seconds=30, report_endpoint_failure=lambda event: None,
                retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
            )
        self.assertIs(caught.exception.owner, endpoints.owner)
        self.assertEqual(endpoints.owner.accepted_result.value[0], {'value': 7})
        self.assertNotIn('protected endpoint cleanup', str(caught.exception))
        self.assertFalse(endpoints.released)
