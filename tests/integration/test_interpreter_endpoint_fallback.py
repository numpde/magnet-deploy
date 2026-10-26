"""Exercise endpoint ordering, single-send fallback and semantic repair together.

Only the SDK transport port is simulated: configuration loading, both capability
schemas, SDK response admission, reasoning replay and fallback use production code.
These tests run in the normal network-isolated integration container, without
credentials or models. Live model quality remains in interpreter/model-behavior.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from provider_core.transport import ExchangeFailed, HttpResponse

from magnet_provider.interpreter import (
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    ReportedInputProblem,
    interpret,
)
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatCallPolicy,
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)
from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02


_FIXTURES = Path('/test-suites/model_behavior/fixtures')
_BINDINGS = (
    ('e01', e01, e01.E01InterpretationCapability),
    ('e02', e02, e02.InterpretationCapability),
)


def _completion(value, *, invalid=False, problem=False, call_id):
    arguments = {'message': 'Provide the missing molecular formula.'} if problem else {'value': value, 'verbosity': 'medium'}
    return {'choices': [{'finish_reason': 'tool_calls', 'message': {
        'role': 'assistant', 'content': None,
        'reasoning_content': 'Private fixture reasoning.',
        'tool_calls': [{'id': call_id, 'type': 'function', 'function': {
            'name': 'report_input_problem' if problem else 'submit_interpretation',
            'arguments': 'not JSON' if invalid else json.dumps(arguments),
        }}],
    }}]}


class InterpreterEndpointFallbackTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def route(self, implementation, module, capability_factory, behavior):
        corpus = json.loads((_FIXTURES / 'interpreter_cases.json').read_text())
        scenario = next(s for s in corpus['scenarios'] if s['id'] == 'ethanol__clear_table')
        fixture = scenario['variants'][implementation]
        value = fixture['expected_interpretation']
        capability = capability_factory()
        expected = capability.construct_interpretation(value)
        requests = []
        transports = []
        retired = []
        failures = []

        async def handle(request):
            body = json.loads(request.content)
            primary = request.url.host == 'primary.example.test'
            requests.append((request.url.host, body))
            if behavior == 'all_unavailable' or (primary and behavior == 'connection'):
                raise ExchangeFailed('Fixture connection failure', primary=ConnectionRefusedError(111, 'fixture refusal'))
            if primary and behavior == 'timeout':
                raise ExchangeFailed('Fixture request deadline expired', primary=TimeoutError())
            if behavior == 'all_503' or (primary and behavior == 'unavailable'):
                response = HttpResponse(503, (), b'{"error":{"message":"busy"}}')
            elif primary and behavior == 'busy':
                response = HttpResponse(429, (), b'{"error":{"message":"busy"}}')
            else:
                submitted = deepcopy(value)
                if primary and behavior == 'hydrogen' and len(requests) == 1:
                    submitted['atom_inventory'].append({
                        'atomic_number': 1, 'isotope': 0, 'formal_charge': 0, 'count': 6,
                    })
                response = HttpResponse(200, (), json.dumps(_completion(
                    submitted, invalid=primary and behavior == 'protocol',
                    problem=primary and behavior == 'reported_problem',
                    call_id=f"fixture-call-{len(requests)}",
                )).encode())
            return response

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Create fallback first: ordering must come from names, not creation.
            for filename, name in (('10-fallback.toml', 'fallback'), ('05-primary.toml', 'primary')):
                (root / filename).write_text(
                    f'id = "{name}"\nbase_url = "https://{name}.example.test/v1"\n'
                    f'api_key = "fixture-only"\nmodel = "{name}-model"\n'
                )
            # A disabled file must not even be parsed, regardless of its prefix.
            (root / '00-disabled.toml.disabled').write_text('deliberately invalid TOML')
            policy = OpenAIChatCallPolicy(request_timeout_seconds=1, turn_timeout_seconds=3)
            specs = load_openai_chat_endpoint_specs(root, policy)
            self.assertEqual([s.endpoint.configuration_id for s in specs], ['primary', 'fallback'])
            class Transport:
                retirement_confirmed = True
                last_failure = None

                async def exchange(self, request, *, owner, **_limits):
                    self.owner = owner
                    if request.url.host == 'fallback.example.test' and requests:
                        self_test.assertIn('primary', retired)
                    return await handle(request)

                async def retire(self, *, owner):
                    if hasattr(self, 'owner'):
                        assert owner is self.owner
                    retired.append(owner.spec.configuration_id)

            self_test = self

            def transport():
                instance = Transport()
                transports.append(instance)
                return instance

            with patch('magnet_provider.openai_chat_interpreter.HttpsSettings.new_transport', side_effect=transport):
                endpoints = bind_openai_chat_endpoints(
                    specs, policy,
                    submit_interpretation_description=module.SUBMIT_INTERPRETATION_DESCRIPTION,
                    submit_interpretation_value_schema=module.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                    report_input_problem_description=module.REPORT_INPUT_PROBLEM_DESCRIPTION,
                )
                async def run():
                    return await interpret(
                        source_text=(_FIXTURES / fixture['source_file']).read_text(),
                        capability=capability, endpoints=endpoints.endpoints,
                        interpretation_timeout_seconds=10,
                        report_endpoint_failure=failures.append,
                    )
                try:
                    yield run, expected, requests, failures
                finally:
                    await endpoints.retire()
                    self.assertTrue(all(item.retirement_confirmed for item in transports))

    def assert_selection(self, result, expected, selected, attempted):
        self.assertEqual(result.value, expected)
        self.assertEqual(result.configuration_id, selected)
        self.assertEqual(result.model, selected + '-model')
        self.assertEqual(result.attempted_configuration_ids, attempted)

    async def test_healthy_primary_does_not_contact_fallback(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, 'healthy') as (run, expected, requests, failures):
                    self.assert_selection(await run(), expected, 'primary', ('primary',))
                    self.assertEqual([host for host, _ in requests], ['primary.example.test'])
                    self.assertEqual(failures, [])

    async def test_connection_busy_and_timeout_fall_back_after_one_send(self):
        for binding in _BINDINGS:
            for behavior in ('connection', 'busy', 'unavailable', 'timeout'):
                with self.subTest(implementation=binding[0], behavior=behavior):
                    async with self.route(*binding, behavior) as (run, expected, requests, failures):
                        self.assert_selection(await run(), expected, 'fallback', ('primary', 'fallback'))
                        self.assertEqual([host for host, _ in requests], [
                            'primary.example.test', 'fallback.example.test',
                        ])
                        self.assertEqual(len(failures), 1)
                        self.assertEqual(len(requests[-1][1]['messages']), 3)

    async def test_protocol_repairs_preserve_reasoning_but_fallback_starts_fresh(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, 'protocol') as (run, expected, requests, failures):
                    self.assert_selection(await run(), expected, 'fallback', ('primary', 'fallback'))
                    self.assertEqual([host for host, _ in requests], [
                        'primary.example.test', 'primary.example.test', 'primary.example.test',
                        'fallback.example.test',
                    ])
                    self.assertEqual(len(failures), 1)
                    self.assertEqual([len(body['messages']) for _, body in requests], [3, 6, 9, 3])
                    for _, body in requests[1:3]:
                        retained = [m for m in body['messages'] if m['role'] == 'assistant']
                        self.assertTrue(retained)
                        self.assertTrue(all(m['reasoning_content'] == 'Private fixture reasoning.' for m in retained))
                    self.assertEqual(requests[-1][1]['messages'], requests[0][1]['messages'])

    async def test_e02_implicit_hydrogen_is_repaired_without_fallback(self):
        async with self.route(*_BINDINGS[1], 'hydrogen') as (run, expected, requests, failures):
            self.assert_selection(await run(), expected, 'primary', ('primary',))
            self.assertEqual([host for host, _ in requests], ['primary.example.test'] * 2)
            messages = requests[1][1]['messages']
            self.assertEqual(messages[3]['reasoning_content'], 'Private fixture reasoning.')
            self.assertIn('hydrogen is implicit', json.dumps(messages[4:]))
            self.assertEqual(failures, [])

    async def test_reported_input_problem_does_not_trigger_fallback(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, 'reported_problem') as (run, _, requests, failures):
                    with self.assertRaises(ReportedInputProblem) as caught:
                        await run()
                    self.assertEqual(caught.exception.configuration_id, 'primary')
                    self.assertEqual(caught.exception.attempted_configuration_ids, ('primary',))
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(failures, [])

    async def test_both_endpoints_unavailable_fail_after_bounded_attempts(self):
        for binding in _BINDINGS:
            for behavior in ('all_unavailable', 'all_503'):
                with self.subTest(implementation=binding[0], behavior=behavior):
                    async with self.route(*binding, behavior) as (run, _, requests, failures):
                        with self.assertRaises(InterpreterUnavailable) as caught:
                            await run()
                        self.assertIs(caught.exception.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
                        self.assertEqual(caught.exception.attempted_configuration_ids, ('primary', 'fallback'))
                        self.assertEqual([host for host, _ in requests], [
                            'primary.example.test', 'fallback.example.test',
                        ])
                        self.assertEqual(len(failures), 2)
