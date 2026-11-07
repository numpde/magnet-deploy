"""Exercise model deadlines through Magnet and the installed supervised HTTPS transport."""

import asyncio
from dataclasses import replace
import json
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.api_config import https_trust
from provider_core.chat import ChatEndpointSpec
from magnet_provider.interpreter import InterpreterUnavailable, InterpreterUnavailableReason, interpret
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatEndpointSpec, bind_openai_chat_endpoints,
)
from magnet_provider.provider_pacing import paced_wait
from magnet_provider.text_provenance import UserProvidedText
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02
from magnet_provider_bindings.e_02_ch_nmrexp.analysis_failure_policy import POLICY_PATH, parse_analysis_failure_policy
from prose_service_peer import ProseServicePeer


async def _withhold_response_headers(_body):
    # Do not send a response until the real SDK child expires and retires.
    await asyncio.Future()


def _endpoints(peer):
    return bind_openai_chat_endpoints((OpenAIChatEndpointSpec(
        endpoint=ChatEndpointSpec(
            configuration_id="deadline", model="fixture-model", url=peer.url,
            api_key="fixture-key", reasoning_effort=None,
        ),
        trust=https_trust(peer.ca, label="Magnet deadline test service"),
    ),),
        submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
        submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
        report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION)


class InterpreterDeadlineRetirementTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_response_retires_before_reporting_exhaustion(self):
        async with ProseServicePeer(_withhold_response_headers) as peer:
            endpoints = _endpoints(peer)
            admission = AsyncMock()
            try:
                with self.assertRaises(InterpreterUnavailable) as caught:
                    await asyncio.wait_for(interpret(
                        source_text=UserProvidedText("Fixture input"),
                        capability=e02.InterpretationCapability(), endpoints=endpoints,
                        interpretation_timeout_seconds=2,
                        report_endpoint_failure=lambda event: None,
                        retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                        admit_interpretation=admission,
                    ), 12)
                self.assertIs(caught.exception.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
                self.assertEqual(1, len(peer.requests))
                self.assertEqual(set(), endpoints._interpretations,
                                 "The original model HTTP child must retire before reporting failure")
                admission.assert_not_awaited()
            finally:
                await endpoints.retire()

    async def test_deadline_delivers_failure_and_allows_the_next_job(self):
        from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
        from magnet_provider.controller import SelectedJobDisposition
        from test_live_attempt_controller import _Scenario
        import test_live_attempt_controller as live_fixture

        async with ProseServicePeer(_withhold_response_headers) as peer:
            endpoints = _endpoints(peer)
            backend = SimpleNamespace(
                ensure_ready=AsyncMock(), validate_model_input=AsyncMock(),
                generate=AsyncMock(), aclose=AsyncMock(),
            )
            processor = e02.AnalysisProcessor(
                interpreter_endpoints=endpoints, interpretation_timeout_seconds=2,
                generation_backend=backend,
            )
            with tempfile.TemporaryDirectory() as directory:
                scenario = _Scenario(directory)
                scenario.processor = processor
                scenario.pace = paced_wait
                policy = parse_analysis_failure_policy(POLICY_PATH.read_bytes())
                implementation = replace(
                    scenario.lane.configured.implementation,
                    identity=AnalysisImplementationIdentity("fixture", processor.analysis_kind_ref),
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
                    with patch.object(live_fixture, "KIND", processor.analysis_kind_ref):
                        first = await asyncio.wait_for(scenario.run(kind=processor.analysis_kind_ref), 15)
                        second = await asyncio.wait_for(scenario.run(
                            job="job:two", kind=processor.analysis_kind_ref), 15)
                    self.assertIs(first, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                    self.assertIs(second, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                    self.assertGreaterEqual(len(peer.requests), 1)
                    self.assertEqual(2, len(scenario.controllers))
                    self.assertTrue(all(owner.shutdown_ready for owner in scenario.controllers))
                    self.assertEqual(len(scenario.deliveries), 2)
                    self.assertEqual(
                        [item for item in scenario.order if item.startswith("start:")],
                        ["start:job:one", "start:job:two"])
                    self.assertEqual(
                        [item for item in scenario.order if item.startswith("ack:")],
                        ["ack:job:one", "ack:job:two"])
                    for delivery in scenario.deliveries:
                        self.assertEqual(len(delivery._transport.requests), 1)
                        request = delivery._transport.requests[0]
                        self.assertIn("/fail/", request.url.path)
                        self.assertEqual(json.loads(request.content)["failure_code"], "interpretation_failed")
                    backend.validate_model_input.assert_not_awaited()
                    backend.generate.assert_not_awaited()
                finally:
                    await endpoints.retire()
