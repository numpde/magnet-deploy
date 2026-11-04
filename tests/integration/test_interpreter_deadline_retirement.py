"""Exercise a model deadline through Magnet and the installed shared transport."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.interpreter import InterpreterUnavailable, InterpreterUnavailableReason, interpret
from magnet_provider.openai_chat_interpreter import bind_openai_chat_endpoints, load_openai_chat_endpoint_specs
from magnet_provider.text_provenance import UserProvidedText
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02
from magnet_provider_bindings.e_02_ch_nmrexp.analysis_failure_policy import POLICY_PATH, parse_analysis_failure_policy


class InterpreterDeadlineRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_response_retires_before_reporting_exhaustion(self):
        entered = asyncio.Event()
        clients = []

        class WaitingForHeaders:
            def __init__(self, **_settings):
                self.closed = False
                clients.append(self)

            async def handle_async_request(self, request):
                entered.set()
                await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'model.toml').write_text(
                'url = "https://model.example.test/v1/chat/completions"\n'
                'key_file = "fixture.key"\nmodel = "fixture-model"\n'
            )
            (root / 'fixture.key').write_text('fixture-only')
            endpoints = bind_openai_chat_endpoints(
                load_openai_chat_endpoint_specs(root),
                submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
                submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
            )
            admission = AsyncMock()
            try:
                with patch('provider_core.transport.httpcore.AsyncConnectionPool', WaitingForHeaders):
                    with self.assertRaises(InterpreterUnavailable) as caught:
                        await asyncio.wait_for(interpret(
                            source_text=UserProvidedText('Fixture input'),
                            capability=e02.InterpretationCapability(), endpoints=endpoints,
                            interpretation_timeout_seconds=2,
                            report_endpoint_failure=lambda event: None,
                            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                            admit_interpretation=admission,
                        ), 10)
                self.assertTrue(entered.is_set())
                self.assertIs(caught.exception.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
                self.assertEqual(len(clients), 1)
                self.assertTrue(clients[0].closed)
                admission.assert_not_awaited()
            finally:
                # Let the same exchange finish before reobserving its owner.
                await asyncio.sleep(0.05)
                await endpoints.retire()
                self.assertTrue(entered.is_set())
                self.assertEqual(len(clients), 1)
                self.assertTrue(clients[0].closed)
                admission.assert_not_awaited()

    async def test_deadline_delivers_failure_and_allows_the_next_job(self):
        from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
        from magnet_provider.controller import SelectedJobDisposition
        from test_live_attempt_controller import _Scenario
        import test_live_attempt_controller as live_fixture

        entered, clients = asyncio.Event(), []

        class WaitingForHeaders:
            def __init__(self, **_settings):
                self.closed = False
                clients.append(self)

            async def handle_async_request(self, request):
                entered.set()
                await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'model.toml').write_text(
                'url = "https://model.example.test/v1/chat/completions"\n'
                'key_file = "fixture.key"\nmodel = "fixture-model"\n'
            )
            (root / 'fixture.key').write_text('fixture-only')
            endpoints = bind_openai_chat_endpoints(
                load_openai_chat_endpoint_specs(root),
                submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
                submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
            )
            backend = SimpleNamespace(
                ensure_ready=AsyncMock(), validate_model_input=AsyncMock(),
                generate=AsyncMock(), aclose=AsyncMock(),
            )
            processor = e02.AnalysisProcessor(
                interpreter_endpoints=endpoints, interpretation_timeout_seconds=2,
                generation_backend=backend,
            )
            scenario = _Scenario(directory)
            scenario.processor = processor
            policy = parse_analysis_failure_policy(POLICY_PATH.read_bytes())
            implementation = replace(
                scenario.lane.configured.implementation,
                identity=AnalysisImplementationIdentity('fixture', processor.analysis_kind_ref),
                result_schema_id=e02.RESULT_SCHEMA_ID, maximum_result_bytes=e02.MAX_RESULT_BYTES,
            )
            generation = replace(scenario.lane.authority.generation, analysis_kind_ref=processor.analysis_kind_ref)
            scenario.lane = replace(
                scenario.lane, processor=processor,
                configured=replace(scenario.lane.configured, implementation=implementation),
                authority=replace(scenario.lane.authority, generation=generation,
                                  result_schema_id=e02.RESULT_SCHEMA_ID,
                                  maximum_result_bytes=e02.MAX_RESULT_BYTES, failure_policy=policy),
            )
            try:
                with patch.object(live_fixture, 'KIND', processor.analysis_kind_ref), patch(
                    'provider_core.transport.httpcore.AsyncConnectionPool', WaitingForHeaders,
                ):
                    first = await asyncio.wait_for(scenario.run(kind=processor.analysis_kind_ref), 10)
                    second = await asyncio.wait_for(scenario.run(job='job:two', kind=processor.analysis_kind_ref), 10)
                self.assertIs(first, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                self.assertIs(second, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                self.assertTrue(entered.is_set())
                self.assertEqual(len(clients), 2)
                self.assertTrue(all(client.closed for client in clients))
                self.assertTrue(all(owner.shutdown_ready for owner in scenario.controllers))
                self.assertEqual(len(scenario.deliveries), 2)
                self.assertEqual([entry for entry in scenario.order if entry.startswith('start:')],
                                 ['start:job:one', 'start:job:two'])
                self.assertEqual([entry for entry in scenario.order if entry.startswith('ack:')],
                                 ['ack:job:one', 'ack:job:two'])
                for delivery in scenario.deliveries:
                    self.assertEqual(len(delivery._transport.requests), 1)
                    request = delivery._transport.requests[0]
                    self.assertIn('/fail/', request.url.path)
                    self.assertEqual(json.loads(request.content)['failure_code'], 'interpretation_failed')
                backend.validate_model_input.assert_not_awaited()
                backend.generate.assert_not_awaited()
            finally:
                await asyncio.sleep(0.05)
                await endpoints.retire()
