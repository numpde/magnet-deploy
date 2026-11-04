"""Exercise real Magnet bindings and the installed shared interpreter offline."""

from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.transport import HttpResponse
from magnet_provider.interpreter import InterpreterUnavailable, InterpreterUnavailableReason, interpret
from magnet_provider.openai_chat_interpreter import bind_openai_chat_endpoints, load_openai_chat_endpoint_specs
from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02


_FIXTURES = Path('/test-suites/model_behavior/fixtures')
_BINDINGS = (('e01', e01, e01.E01InterpretationCapability),
             ('e02', e02, e02.InterpretationCapability))


def _completion(name, arguments, call_id):
    return json.dumps({'choices': [{'finish_reason': 'tool_calls', 'message': {
        'role': 'assistant', 'content': None,
        'tool_calls': [{'id': call_id, 'type': 'function', 'function': {
            'name': name, 'arguments': json.dumps(arguments),
        }}],
    }}]}).encode()


class InterpreterEndpointFallbackTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def route(self, implementation, module, capability_factory, *, handoff, repair=False, unavailable=False):
        corpus = json.loads((_FIXTURES / 'interpreter_cases.json').read_text())
        scenario = next(item for item in corpus['scenarios'] if item['id'] == 'ethanol__clear_table')
        fixture = scenario['variants'][implementation]
        capability = capability_factory()
        expected = capability.construct_interpretation(fixture['expected_interpretation'])
        requests, retired = [], []
        private_report = 'The private report claims the input is incomplete.'

        class Transport:
            retirement_confirmed = True
            last_failure = None

            def __init__(self, **_settings):
                self.owner = None

            async def exchange_decoded(self, request, *, owner, **_limits):
                self.owner = owner
                body = json.loads(request.content)
                requests.append((request.url.host, body))
                if request.url.host == 'fallback.example.test':
                    self_test.assertIn('05-primary', retired)
                if unavailable:
                    return HttpResponse(400, (), b'{"error":{"message":"unavailable"}}')
                if handoff and request.url.host == 'primary.example.test':
                    payload = _completion('report_interpretation_problem', {'message': private_report}, f'call-{len(requests)}')
                else:
                    value = deepcopy(fixture['expected_interpretation'])
                    if repair and len(requests) == 1:
                        if implementation == 'e01':
                            value['nmr']['peaks'][0]['shift_lo'] = 'not-a-number'
                        else:
                            value['atom_inventory'].append({
                                'atomic_number': 1, 'isotope': 0, 'formal_charge': 0, 'count': 6,
                            })
                    payload = _completion('submit_interpretation', {
                        'value': value, 'verbosity': 'medium',
                    }, f'call-{len(requests)}')
                return HttpResponse(200, (), payload)

            async def retire(self, *, owner):
                if self.owner is not None:
                    self_test.assertIs(owner, self.owner)
                retired.append(owner.spec.configuration_id)

        self_test = self
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for filename, host in (('10-fallback.toml', 'fallback'), ('05-primary.toml', 'primary')):
                (root / filename).write_text(
                    f'url = "https://{host}.example.test/v1/chat/completions"\n'
                    f'key_file = "fixture.key"\nmodel = "{host}-model"\n'
                )
            (root / 'fixture.key').write_text('fixture-only')
            (root / '00-disabled.toml.disabled').write_text('not TOML')
            specs = load_openai_chat_endpoint_specs(root)
            self.assertEqual([item.endpoint.configuration_id for item in specs], ['05-primary', '10-fallback'])
            with patch('provider_core.chat.HttpTransport', Transport):
                endpoints = bind_openai_chat_endpoints(
                    specs,
                    submit_interpretation_description=module.SUBMIT_INTERPRETATION_DESCRIPTION,
                    submit_interpretation_value_schema=module.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                    report_interpretation_problem_description=module.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
                )
                admission = AsyncMock()
                try:
                    try:
                        result = await interpret(
                            source_text=(_FIXTURES / fixture['source_file']).read_text(),
                            capability=capability, endpoints=endpoints,
                            interpretation_timeout_seconds=10,
                            report_endpoint_failure=lambda event: None,
                            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                            admit_interpretation=admission,
                        )
                    except InterpreterUnavailable as failure:
                        result = failure
                    yield result, expected, requests, private_report, admission
                finally:
                    await endpoints.retire()

    async def test_healthy_first_model_prepares_once(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, handoff=False) as (result, expected, requests, _, admission):
                    self.assertEqual(result.value, expected)
                    self.assertEqual(result.configuration_id, '05-primary')
                    self.assertEqual([host for host, _ in requests], ['primary.example.test'])
                    admission.assert_awaited_once_with(expected)

    async def test_e02_scientific_correction_stays_on_first_model(self):
        async with self.route(*_BINDINGS[1], handoff=False, repair=True) as (result, expected, requests, _, admission):
            self.assertEqual(result.value, expected)
            self.assertEqual([host for host, _ in requests], ['primary.example.test'] * 2)
            self.assertIn('hydrogen is implicit', json.dumps(requests[-1][1]))
            admission.assert_awaited_once_with(expected)

    async def test_e01_scientific_correction_precedes_admission(self):
        async with self.route(*_BINDINGS[0], handoff=False, repair=True) as (result, expected, requests, _, admission):
            self.assertEqual(result.value, expected)
            self.assertEqual([host for host, _ in requests], ['primary.example.test'] * 2)
            self.assertIn('shift_lo', json.dumps(requests[-1][1]))
            admission.assert_awaited_once_with(expected)

    async def test_unverified_problem_hands_off_without_forwarding_private_report(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, handoff=True) as (result, expected, requests, private_report, admission):
                    self.assertEqual(result.value, expected)
                    self.assertEqual(result.configuration_id, '10-fallback')
                    self.assertEqual([host for host, _ in requests], ['primary.example.test', 'fallback.example.test'])
                    self.assertNotIn(private_report, json.dumps(requests[-1][1]))
                    admission.assert_awaited_once_with(expected)

    async def test_all_models_unavailable_does_not_admit_science(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, handoff=False, unavailable=True) as (result, _, requests, _, admission):
                    self.assertIsInstance(result, InterpreterUnavailable)
                    self.assertIs(result.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
                    self.assertEqual([host for host, _ in requests], ['primary.example.test', 'fallback.example.test'])
                    admission.assert_not_awaited()
