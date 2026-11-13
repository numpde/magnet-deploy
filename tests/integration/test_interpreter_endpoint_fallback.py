"""Exercise real Magnet fallback, repairs and admission over installed SDK TLS."""

from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.result_verbosity import ResultVerbosity

from magnet_provider.interpreter import (
    InterpreterProtocolError, InterpreterUnavailable, InterpreterUnavailableReason, _dispatch, interpret,
)
from magnet_provider.openai_chat_interpreter import bind_openai_chat_endpoints, load_openai_chat_endpoint_specs
from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02
from prose_service_peer import ProseServicePeer


_FIXTURES = Path("/test-suites/model_behavior/fixtures")
_BINDINGS = (("e01", e01, e01.E01InterpretationCapability),
             ("e02", e02, e02.InterpretationCapability))


def _completion(name, arguments, call_id):
    return json.dumps({"choices": [{"finish_reason": "tool_calls", "message": {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments),
        }}],
    }}]}).encode()


class InterpreterEndpointFallbackTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def route(self, implementation, module, capability_factory, *, handoff, repair=False, unavailable=False,
                    first_submission=None):
        corpus = json.loads((_FIXTURES / "interpreter_cases.json").read_text())
        scenario = next(item for item in corpus["scenarios"] if item["id"] == "ethanol__clear_table")
        fixture = scenario["variants"][implementation]
        capability = capability_factory()
        expected = capability.construct_interpretation(fixture["expected_interpretation"])
        requests = []
        private_report = "The private report claims the input is incomplete."

        def reply(route_name):
            def send(body):
                request = json.loads(body)
                requests.append((route_name, request))
                if unavailable:
                    return 400, (), b'{"error":{"message":"unavailable"}}'
                if handoff and route_name == "primary":
                    payload = _completion("report_interpretation_problem",
                                          {"message": private_report}, f"call-{len(requests)}")
                else:
                    value = deepcopy(fixture["expected_interpretation"])
                    if repair and len(requests) == 1:
                        if implementation == "e01":
                            value["nmr"]["peaks"][0]["shift_lo"] = "not-a-number"
                        else:
                            value["atom_inventory"].append({
                                "atomic_number": 1, "isotope": 0, "formal_charge": 0, "count": 6,
                            })
                    arguments = {"value": value, "verbosity": "medium"}
                    if first_submission is not None and len(requests) == 1:
                        arguments = first_submission
                    payload = _completion("submit_interpretation", arguments, f"call-{len(requests)}")
                return 200, (), payload
            return send

        async with ProseServicePeer(reply("primary")) as primary, ProseServicePeer(
            reply("fallback")
        ) as fallback:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for filename, label, peer in (
                    ("10-fallback.toml", "fallback", fallback),
                    ("05-primary.toml", "primary", primary),
                ):
                    ca_file = f"{label}.pem"
                    (root / ca_file).write_bytes(peer.ca)
                    (root / filename).write_text(
                        f'url = "{peer.url}"\n'
                        f'key_file = "fixture.key"\nmodel = "{label}-model"\n'
                        f'ca_file = "{ca_file}"\n'
                    )
                (root / "fixture.key").write_text("fixture-only")
                (root / "00-disabled.toml.disabled").write_text("not TOML")
                specs = load_openai_chat_endpoint_specs(root)
                self.assertEqual(
                    [spec.endpoint.configuration_id for spec in specs],
                    ["05-primary", "10-fallback"],
                )
                endpoints = bind_openai_chat_endpoints(
                    specs,
                    submit_interpretation_description=module.SUBMIT_INTERPRETATION_DESCRIPTION,
                    submit_interpretation_value_schema=module.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                    submit_interpretation_strict=module.SUBMIT_INTERPRETATION_STRICT,
                    report_interpretation_problem_description=module.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
                )
                admission = AsyncMock()
                try:
                    try:
                        result = await interpret(
                            source_text=(_FIXTURES / fixture["source_file"]).read_text(),
                            capability=capability, endpoints=endpoints,
                            interpretation_timeout_seconds=12,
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
                    self.assertEqual(result.configuration_id, "05-primary")
                    self.assertEqual([route for route, _ in requests], ["primary"])
                    admission.assert_awaited_once_with(expected)

    async def test_e02_scientific_correction_stays_on_first_model(self):
        async with self.route(*_BINDINGS[1], handoff=False, repair=True) as (result, expected, requests, _, admission):
            self.assertEqual(result.value, expected)
            self.assertEqual([route for route, _ in requests], ["primary"] * 2)
            self.assertIn("hydrogen is implicit", json.dumps(requests[-1][1]))
            admission.assert_awaited_once_with(expected)

    async def test_e02_envelope_correction_precedes_scientific_construction_and_admission(self):
        malformed = {"value": {"private-scientific-field": "fixture-private-value"}}
        with self.assertRaises(InterpreterProtocolError) as rejected:
            _dispatch("submit_interpretation", malformed, capability=e02.InterpretationCapability())
        construct = e02.InterpretationCapability.construct_interpretation
        with patch.object(e02.InterpretationCapability, "construct_interpretation",
                          autospec=True, side_effect=construct) as construction:
            async with self.route(*_BINDINGS[1], handoff=False, first_submission=malformed) as (
                result, expected, requests, _, admission
            ):
                self.assertEqual(result.value, expected)
                self.assertEqual(result.configuration_id, "05-primary")
                self.assertIs(result.verbosity, ResultVerbosity.MEDIUM)
                self.assertEqual([route for route, _ in requests], ["primary", "primary"])
                first, corrected = [request for _, request in requests]
                self.assertEqual(first["tools"], corrected["tools"])
                parameters = first["tools"][0]["function"]["parameters"]
                self.assertIs(first["tools"][0]["function"]["strict"], True)
                report = next(tool["function"] for tool in first["tools"]
                              if tool["function"]["name"] == "report_interpretation_problem")
                self.assertIs(report["strict"], True)
                self.assertEqual(set(parameters["required"]), {"value", "verbosity"})
                self.assertEqual(set(parameters["properties"]), {"value", "verbosity"})
                self.assertFalse(parameters["additionalProperties"])
                corrections = corrected["messages"][len(first["messages"]):]
                feedback = [message for message in corrections if message["role"] == "tool"]
                self.assertEqual(len(feedback), 1)
                self.assertEqual(feedback[0]["tool_call_id"], "call-1")
                self.assertEqual(feedback[0]["content"], rejected.exception.reason)
                self.assertNotIn("private-scientific-field", feedback[0]["content"])
                self.assertNotIn("fixture-private-value", feedback[0]["content"])
                # The route constructs its expected specimen once; only the
                # corrected submission may reach the scientific constructor.
                self.assertEqual(construction.call_count, 2)
                self.assertEqual(construction.call_args_list[0].args[1],
                                 construction.call_args_list[1].args[1])
                admission.assert_awaited_once_with(expected)

    async def test_e01_scientific_correction_precedes_admission(self):
        async with self.route(*_BINDINGS[0], handoff=False, repair=True) as (result, expected, requests, _, admission):
            self.assertEqual(result.value, expected)
            self.assertEqual([route for route, _ in requests], ["primary"] * 2)
            self.assertIn("shift_lo", json.dumps(requests[-1][1]))
            admission.assert_awaited_once_with(expected)

    async def test_unverified_problem_hands_off_without_forwarding_private_report(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, handoff=True) as (result, expected, requests, private_report, admission):
                    self.assertEqual(result.value, expected)
                    self.assertEqual(result.configuration_id, "10-fallback")
                    self.assertEqual([route for route, _ in requests], ["primary", "fallback"])
                    self.assertNotIn(private_report, json.dumps(requests[-1][1]))
                    admission.assert_awaited_once_with(expected)

    async def test_all_models_unavailable_does_not_admit_science(self):
        for binding in _BINDINGS:
            with self.subTest(implementation=binding[0]):
                async with self.route(*binding, handoff=False, unavailable=True) as (result, _, requests, _, admission):
                    self.assertIsInstance(result, InterpreterUnavailable)
                    self.assertIs(result.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
                    self.assertEqual([route for route, _ in requests], ["primary", "fallback"])
                    admission.assert_not_awaited()
