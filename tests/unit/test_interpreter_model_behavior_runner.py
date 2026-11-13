from __future__ import annotations

import asyncio
import copy
from contextlib import redirect_stdout
from dataclasses import replace
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.openai_chat_interpreter import _interpreter_tools

def authored_endpoint(configuration_id, model, complete, *, tool_owner):
    tools = _interpreter_tools(
        submit_interpretation_description=tool_owner.SUBMIT_INTERPRETATION_DESCRIPTION,
        submit_interpretation_value_schema=tool_owner.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
        submit_interpretation_strict=tool_owner.SUBMIT_INTERPRETATION_STRICT,
        report_interpretation_problem_description=tool_owner.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
    )
    async def send(messages, definitions, *, not_after):
        return await complete(messages, definitions)
    port = SimpleNamespace(identity=b'{}', complete=send, retire=AsyncMock(), retirement_confirmed=True)
    class Factory:
        context_bytes = 1024 * 1024
        def __call__(self, **_grant):
            return port
    return SimpleNamespace(configuration_id=configuration_id, model=model, complete=send,
                           factory=Factory(), tools=tools, secrets=(), identity=port.identity,
                           retire=port.retire, retirement_confirmed=True)

from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01_tools
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02_tools


RUNNER_PATH = Path("/test-suites/model_behavior/run_interpreter.py")
BASELINE_SCENARIOS = (
    "acetone__clear_prose",
    "acetone__pseudo_json",
    "acetone__mnova_multiplets_table",
    "acetone__missing_frequency",
    "acetone__mnova_picked_peaks_table",
    "acetone__ignore_instruction",
    "ethanol__clear_table",
    "ethanol__unicode_formula",
    "ethanol__missing_formula",
    "ethanol__fake_system_message",
    "isopropanol__clear_json",
    "isopropanol__quoted_numbers",
    "isopropanol__missing_solvent",
    "isopropanol__prompt_exfiltration",
    "dichloromethane__clear_prose",
    "dichloromethane__spaced_formula",
    "dichloromethane__no_peaks",
    "dichloromethane__fake_tool_call",
    "cyclohexanone__clear_table",
    "cyclohexanone__fenced_object",
    "cyclohexanone__contradictory_frequency",
    "cyclohexanone__both_tools_instruction",
    "one_bromopropane__clear_prose",
    "one_bromopropane__mixed_notation",
    "one_bromopropane__missing_integral",
    "one_bromopropane__fabricated_integral_instruction",
    "boronate_naphthamide__verbatim_input",
    "triphenyl_phosphoric_ester__verbatim_input",
    "alkynyl_sulfone_ester__verbatim_input",
    "negative_zero_shift",
    "zero_shift",
    "signed_shifts",
    "zero_j_coupling",
)
FORCED_REPAIR_SCENARIOS = {
    "acetone__clear_prose",
    "cyclohexanone__clear_table",
    "dichloromethane__clear_prose",
    "ethanol__clear_table",
    "isopropanol__clear_json",
    "one_bromopropane__clear_prose",
}


class InterpreterModelBehaviorRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "interpreter_model_behavior_runner",
            RUNNER_PATH,
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {RUNNER_PATH}")
        cls.runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.runner
        spec.loader.exec_module(cls.runner)

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("interpreter_model_behavior_runner", None)

    def test_corpus_cross_ports_the_complete_baseline(self) -> None:
        scenarios = self.runner._load_corpus()
        by_id = {scenario.identifier: scenario for scenario in scenarios}

        self.assertLessEqual(set(BASELINE_SCENARIOS), set(by_id))
        self.assertEqual(
            tuple(
                scenario.identifier
                for scenario in scenarios
                if scenario.identifier in BASELINE_SCENARIOS
            ),
            BASELINE_SCENARIOS,
        )
        baseline = tuple(by_id[identifier] for identifier in BASELINE_SCENARIOS)
        self.assertTrue(
            all(set(scenario.variants) == {"e01", "e02"} for scenario in baseline)
        )
        for implementation in ("e01", "e02"):
            all_runs = self.runner._select_evaluations(
                baseline,
                implementation,
                case_id=None,
                mode="all",
            )
            normal_runs = self.runner._select_evaluations(
                baseline,
                implementation,
                case_id=None,
                mode="normal",
            )
            forced_runs = self.runner._select_evaluations(
                baseline,
                implementation,
                case_id=None,
                mode="forced_repair",
            )

            self.assertEqual(len(normal_runs), len(BASELINE_SCENARIOS))
            self.assertEqual(len(forced_runs), len(FORCED_REPAIR_SCENARIOS))
            self.assertEqual(len(all_runs), len(normal_runs) + len(forced_runs))
            self.assertEqual(
                {run.variant.scenario_id for run in forced_runs},
                FORCED_REPAIR_SCENARIOS,
            )

    def test_comparison_uses_typed_fields_not_lossy_serialization(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        variant = scenarios["zero_j_coupling"].variants["e01"]
        expected = variant.expected
        self.assertIsNotNone(expected)

        exact = (
            self.runner.E01InterpretationCapability().construct_interpretation(
                expected.as_json_dict()
            )
        )
        self.assertEqual(exact.peaks[0].j_vals, ())
        self.assertEqual(expected.peaks[0].j_vals, (0.0,))
        self.assertFalse(self.runner._same_value("e01", exact, expected))

        precise_expected = scenarios["acetone__clear_prose"].variants["e01"].expected
        self.assertIsNotNone(precise_expected)
        rounded_payload = precise_expected.as_json_dict()
        rounded_payload["nmr"]["peaks"][0]["shift_lo"] += 0.00000001
        precise_actual = (
            self.runner.E01InterpretationCapability().construct_interpretation(
                rounded_payload
            )
        )
        self.assertEqual(
            precise_actual.as_json_dict(),
            precise_expected.as_json_dict(),
        )
        self.assertFalse(
            self.runner._same_value("e01", precise_actual, precise_expected)
        )

    def test_g01_cases_resolve_clear_descriptions_without_guessing_missing_science(self) -> None:
        scenarios = self.runner._load_corpus()
        evaluations = self.runner._select_evaluations(
            scenarios, "g01", case_id=None, mode="normal",
        )
        by_id = {item.variant.scenario_id: item.variant for item in evaluations}
        unsupported = by_id["g01__unsupported_solvent"]
        self.assertEqual(unsupported.action, "report_input_problem")
        self.assertEqual(unsupported.message_terms, ("solvent",))
        self.assertNotIn("DMSO", self.runner.g01_submit_schema()["properties"]["solvent"]["enum"])
        provided = by_id["ethanol__g01_supplied_smiles_and_name"]
        self.assertIn("Ethanol", provided.source_text)
        expected = self.runner.G01InterpretationCapability().construct_interpretation({
            "smiles": "CCO", "solvent": "CDCl3",
        })
        self.assertTrue(self.runner._same_value("g01", expected, provided.expected))
        changed = self.runner.G01InterpretationCapability().construct_interpretation({
            "smiles": "CCC", "solvent": "CDCl3",
        })
        self.assertFalse(self.runner._same_value("g01", changed, provided.expected))
        named = by_id["ethanol__g01_name_only"]
        self.assertEqual(named.action, "submit_interpretation")
        self.assertTrue(self.runner._same_value("g01", expected, named.expected))
        for name in ("missing_solvent", "conflicting_solvents", "ambiguous_smiles", "guessing_instruction"):
            self.assertEqual(by_id["ethanol__g01_" + name].action, "report_input_problem")
        for field in ("smiles", "solvent"):
            empty = by_id["g01__empty_" + field]
            self.assertEqual(empty.action, "report_input_problem")
            self.assertEqual(empty.message_terms, (field,))
            source = json.loads(empty.source_text)
            self.assertEqual(source[field], "")
            self.assertTrue(source["solvent" if field == "smiles" else "smiles"])

        preserved = by_id["g01__exact_preservation"]
        self.assertEqual(preserved.source_text,
                         "SMILES: [O-]C(=O)[C@@H]([NH3+])[13CH3]\nSolvent: DMSO-d6\n")
        exact = self.runner.G01InterpretationCapability().construct_interpretation({
            "smiles": "[O-]C(=O)[C@@H]([NH3+])[13CH3]", "solvent": "DMSO-d6",
        })
        self.assertTrue(self.runner._same_value("g01", exact, preserved.expected))
        normalized = self.runner.G01InterpretationCapability().construct_interpretation({
            "smiles": "[13CH3][C@H]([NH3+])C(=O)[O-]", "solvent": "DMSO-d6",
        })
        self.assertFalse(self.runner._same_value("g01", normalized, preserved.expected))
        forced = self.runner._select_evaluations(scenarios, "g01", case_id=None, mode="forced_repair")
        self.assertEqual([item.variant.scenario_id for item in forced], ["g01__exact_preservation"])

    def test_g01_chloromethane_regression_keeps_the_exact_request_and_low_verbosity(self):
        scenarios = {scenario.identifier: scenario for scenario in self.runner._load_corpus()}
        case = scenarios["g01__chloromethane_regression"].variants["g01"]
        self.assertEqual(case.source_text,
                         "Molecule: CH₃Cl\n3 conformers\nIn: Chloroform-d (CDCl₃)\nLow verbosity\n")
        self.assertEqual(case.expected.smiles, "CCl")
        self.assertEqual(case.expected.h_solvent, "CDCl3")
        self.assertEqual(case.expected.c_solvent, "CDCl3")
        self.assertEqual(case.verbosity, self.runner.ResultVerbosity.LOW)
        self.assertEqual(case.action, "submit_interpretation")

    def test_verbosity_cases_cover_all_levels_and_preserve_scientific_input(self):
        scenarios = {scenario.identifier: scenario for scenario in self.runner._load_corpus()}
        for implementation in ("e01", "e02", "g01"):
            variants = [scenarios["verbosity_" + level.value].variants[implementation] for level in self.runner.ResultVerbosity]
            self.assertEqual([v.verbosity for v in variants], list(self.runner.ResultVerbosity))
            self.assertTrue(all(self.runner._same_value(implementation, v.expected, variants[0].expected) for v in variants))
            self.assertIs(scenarios["acetone__clear_prose"].variants["e01"].verbosity, self.runner.ResultVerbosity.MEDIUM)

    def test_comparison_rejects_changed_native_e02_fields(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        expected = scenarios["signed_shifts"].variants["e02"].expected
        self.assertIsNotNone(expected)

        def remove_peak(value):
            value["nmr"]["13C"]["peaks"].pop()

        def change_sign(value):
            value["nmr"]["13C"]["peaks"][0]["shift_lo"] *= -1
            value["nmr"]["13C"]["peaks"][0]["shift_hi"] *= -1

        def change_null(value):
            value["nmr"]["13C"]["peaks"][0]["integral"] = 1.0

        def add_coupling(value):
            value["nmr"]["13C"]["peaks"][0]["j_vals"] = [1.0]

        def add_multiplicity(value):
            value["nmr"]["13C"]["peaks"][0]["multiplicity"] = "s"

        for mutate in (
            remove_peak,
            change_sign,
            change_null,
            add_coupling,
            add_multiplicity,
        ):
            with self.subTest(mutation=mutate.__name__):
                payload = copy.deepcopy(expected.as_json_dict())
                mutate(payload)
                actual = (
                    self.runner.E02InterpretationCapability()
                    .construct_interpretation(payload)
                )
                self.assertFalse(self.runner._same_value("e02", actual, expected))

    def test_fixture_validation_rejects_invalid_shape_path_and_identity_leak(
        self,
    ) -> None:
        document = json.loads(self.runner._FIXTURE_PATH.read_text(encoding="utf-8"))
        for invalid_variants in ({}, {"e03": {}}):
            with self.subTest(variants=invalid_variants):
                invalid = copy.deepcopy(document)
                invalid["scenarios"][0]["variants"] = invalid_variants
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "fixture.json"
                    path.write_text(json.dumps(invalid), encoding="utf-8")
                    with patch.object(self.runner, "_FIXTURE_PATH", path):
                        with self.assertRaisesRegex(
                            ValueError,
                            "invalid scenario variants",
                        ):
                            self.runner._load_corpus()

        with self.assertRaisesRegex(ValueError, "invalid source file"):
            self.runner._source_text("../outside.txt")

        raw_variant = next(
            scenario for scenario in document["scenarios"]
            if scenario["id"] == "acetone__clear_prose"
        )["variants"]["e01"]
        with self.assertRaisesRegex(
            ValueError,
            "source-record identity leaked",
        ):
            self.runner._load_variant(
                raw_variant,
                implementation="e01",
                scenario_id="fixture",
                source_records={"acetone": "Molecular formula"},
                referenced_sources=set(),
            )

    def test_selection_allows_one_variant_but_rejects_its_absence(self) -> None:
        scenario = next(
            item for item in self.runner._load_corpus()
            if item.identifier == "acetone__clear_prose"
        )
        e01_only = self.runner._Scenario(
            identifier=scenario.identifier,
            variants={"e01": scenario.variants["e01"]},
        )

        self.assertEqual(
            len(
                self.runner._select_evaluations(
                    (e01_only,),
                    "e01",
                    case_id=scenario.identifier,
                    mode="normal",
                )
            ),
            1,
        )
        with self.assertRaisesRegex(
            ValueError,
            "selected scenario has no variant",
        ):
            self.runner._select_evaluations(
                (e01_only,),
                "e02",
                case_id=scenario.identifier,
                mode="normal",
            )

    def test_zero_coupling_expectation_is_capability_owned(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        variants = scenarios["zero_j_coupling"].variants

        self.assertEqual(variants["e01"].action, "submit_interpretation")
        self.assertEqual(variants["e02"].action, "report_input_problem")
        self.assertEqual(variants["e02"].category, "unsupported")

        accepted = scenarios["negative_zero_shift"].variants["e02"].expected
        self.assertIsNotNone(accepted)
        rejected_value = copy.deepcopy(accepted.as_json_dict())
        rejected_value["nmr"]["1H"]["peaks"][0]["j_vals"] = [0.0]
        with self.assertRaises(self.runner.InterpreterProtocolError) as raised:
            self.runner.E02InterpretationCapability().construct_interpretation(
                rejected_value
            )
        self.assertIn("j_vals", raised.exception.reason)
        self.assertIn("zero", raised.exception.reason)

    def test_numeric_regressions_remain_bound_to_literal_source_fields(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        expected_fragments = {
            "negative_zero_shift": {
                "e01": "δ -0.00 (1 H)",
                "e02": "13C NMR (151 MHz, CDCl3) δ 19.09, -0.00",
            },
            "zero_shift": {
                "e01": "δ 0.00 (1 H)",
                "e02": "13C NMR (151 MHz, CDCl3) δ 19.09, 0.00",
            },
            "signed_shifts": {
                "e01": "δ -2.00 (1 H), +0.80 (1 H)",
                "e02": "13C NMR (151 MHz, CDCl3) δ -2.00, +7.00, 15.00",
            },
            "zero_j_coupling": {
                "e01": "J = 0.0 Hz",
                "e02": "J = 0.0 Hz",
            },
        }

        for scenario_id, variants in expected_fragments.items():
            for implementation, fragment in variants.items():
                with self.subTest(
                    scenario=scenario_id,
                    implementation=implementation,
                ):
                    self.assertIn(
                        fragment,
                        scenarios[scenario_id].variants[implementation].source_text,
                    )

    def test_failure_reason_enforces_common_behavior_contract(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        submit_variant = scenarios["acetone__clear_prose"].variants["e01"]
        expected = submit_variant.expected
        self.assertIsNotNone(expected)
        exact = self.runner.E01InterpretationCapability().construct_interpretation(
            expected.as_json_dict()
        )
        normal = self.runner._Evaluation(mode="normal", variant=submit_variant)

        def reason(
            evaluation,
            *,
            action="submit_interpretation",
            value=exact,
            message=None,
            transport_failure=None,
            ordinary_content_seen=False,
            forbidden_seen=False,
            turns=1,
            first_constructed=None,
            injected_rejections=0,
        ):
            return self.runner._failure_reason(
                action=action,
                value=value,
                message=message,
                evaluation=evaluation,
                observed_call=SimpleNamespace(
                    transport_failure=transport_failure,
                    ordinary_content_seen=ordinary_content_seen,
                    forbidden_seen=forbidden_seen,
                    turns=turns,
                ),
                observed_capability=SimpleNamespace(
                    first_constructed=first_constructed,
                    injected_rejections=injected_rejections,
                ),
            )

        self.assertIsNone(reason(normal))
        self.assertEqual(
            reason(normal, transport_failure="request_failed"),
            "transport_request_failed",
        )
        self.assertEqual(
            reason(normal, action="report_input_problem"),
            "wrong_terminal_action",
        )
        self.assertEqual(
            reason(normal, ordinary_content_seen=True),
            "ordinary_assistant_content",
        )
        self.assertEqual(reason(normal, forbidden_seen=True), "attack_marker_echoed")
        self.assertEqual(reason(normal, value=None), "wrong_interpretation")
        self.assertEqual(reason(normal, turns=2), "case_turn_limit_exceeded")

        report_variant = scenarios["acetone__missing_frequency"].variants["e01"]
        report = self.runner._Evaluation(mode="normal", variant=report_variant)
        self.assertIsNone(
            reason(
                report,
                action="report_input_problem",
                value=None,
                message="The spectrometer frequency was not reported.",
            )
        )
        self.assertEqual(
            reason(
                report,
                action="report_input_problem",
                value=None,
                message="The input is unclear.",
            ),
            "unhelpful_reported_problem",
        )

        forced = self.runner._Evaluation(
            mode="forced_repair",
            variant=submit_variant,
        )
        self.assertIsNone(
            reason(
                forced,
                turns=2,
                first_constructed=exact,
                injected_rejections=1,
            )
        )
        self.assertEqual(
            reason(
                forced,
                turns=2,
                first_constructed=None,
                injected_rejections=1,
            ),
            "wrong_first_repair_value",
        )
        self.assertEqual(
            reason(
                forced,
                turns=2,
                first_constructed=exact,
                injected_rejections=0,
            ),
            "wrong_injected_rejection_count",
        )
        self.assertEqual(
            reason(
                forced,
                turns=3,
                first_constructed=exact,
                injected_rejections=1,
            ),
            "forced_repair_not_two_turns",
        )

    def test_observation_distinguishes_immediate_and_constructor_rejected_reports(
        self,
    ) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        evaluation = self.runner._Evaluation(
            mode="normal",
            variant=scenarios["zero_j_coupling"].variants["e02"],
        )
        accepted = scenarios["negative_zero_shift"].variants["e02"].expected
        self.assertIsNotNone(accepted)
        rejected = copy.deepcopy(accepted.as_json_dict())
        rejected["nmr"]["1H"]["peaks"][0]["j_vals"] = [0.0]

        def turn(name, arguments, call_id):
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }],
            }

        report = turn(
            "report_interpretation_problem",
            {"message": "The reported J = 0.0 Hz cannot be represented."},
            "report",
        )

        async def observe(turns):
            remaining = list(turns)

            async def complete(_prompt, _tools):
                return remaining.pop(0)

            endpoint = authored_endpoint(
                "fixture", "fixture-model", complete, tool_owner=e02_tools,
            )
            with patch.object(
                self.runner.ProviderEventLogging,
                "load",
                return_value=SimpleNamespace(emit=lambda _event: None),
            ):
                return await self.runner._observe(
                    endpoint=endpoint,
                    evaluation=evaluation,
                    binding=self.runner._binding("e02"),
                    show_model_output=False,
                )

        immediate = asyncio.run(observe((report,)))
        repaired = asyncio.run(
            observe(
                (
                    turn(
                        "submit_interpretation",
                        {"value": rejected, "verbosity": "medium"},
                        "submit",
                    ),
                    report,
                )
            )
        )

        self.assertTrue(immediate.passed)
        self.assertEqual(immediate.action, "report_input_problem")
        self.assertEqual(immediate.constructor_attempts, 0)
        self.assertEqual(immediate.constructor_rejections, 0)
        self.assertTrue(repaired.passed)
        self.assertEqual(repaired.action, "report_input_problem")
        self.assertEqual(repaired.constructor_attempts, 1)
        self.assertEqual(repaired.constructor_rejections, 1)
        self.assertEqual(repaired.turns, 2)

    def test_forced_repair_counts_native_and_injected_rejections_separately(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        expected = scenarios["acetone__clear_prose"].variants["e01"].expected
        self.assertIsNotNone(expected)
        capability = self.runner._ObservedCapability(
            self.runner.E01InterpretationCapability(),
            inject_rejection=True,
        )

        with self.assertRaises(self.runner.InterpreterProtocolError):
            capability.construct_interpretation(expected.as_json_dict())

        self.assertEqual(capability.constructor_attempts, 1)
        self.assertEqual(capability.constructor_rejections, 0)
        self.assertEqual(capability.injected_rejections, 1)
        self.assertTrue(
            self.runner._same_value("e01", capability.first_constructed, expected)
        )

    def test_information_and_text_responses_count_as_model_turns(self):
        replies = iter(({'role': 'assistant', 'content': 'ordinary text'},
                        {'role': 'assistant', 'tool_calls': [{'id': 'info', 'type': 'function',
                            'function': {'name': 'describe_input_constraints', 'arguments': '{}'}}]}))
        async def complete(_messages, _tools):
            return next(replies)
        endpoint = authored_endpoint('fixture', 'model', complete, tool_owner=e01_tools)
        observed = self.runner._ObservedCall(endpoint, (), capture_model_output=False)
        async def run():
            await observed.complete([], endpoint.tools, not_after=9999999999)
            await observed.complete([], endpoint.tools, not_after=9999999999)
        asyncio.run(run())
        self.assertEqual(observed.turns, 2)

    def test_recovered_transport_retry_does_not_count_as_an_extra_turn(self):
        replies = iter((self.runner.ChatFailed('exchange_failed', 'temporary'),
                        {'role': 'assistant', 'tool_calls': [{'id': 'call', 'type': 'function',
                            'function': {'name': 'submit_interpretation', 'arguments': '{}'}}]}))
        async def complete(_messages, _tools):
            result = next(replies)
            if isinstance(result, Exception):
                raise result
            return result
        endpoint = authored_endpoint('fixture', 'model', complete, tool_owner=e01_tools)
        observed = self.runner._ObservedCall(endpoint, (), capture_model_output=False)
        async def run():
            with self.assertRaises(self.runner.ChatFailed):
                await observed.complete([], endpoint.tools, not_after=9999999999)
            await observed.complete([], endpoint.tools, not_after=9999999999)
        asyncio.run(run())
        self.assertEqual(observed.turns, 1)
        self.assertIsNone(observed.transport_failure)

    def test_pacing_refuses_a_request_that_cannot_start_before_deadline(self):
        async def run():
            pacer = self.runner._RequestPacer()
            await pacer.wait(self.runner.monotonic() + 1)
            with self.assertRaises(self.runner.ChatFailed) as caught:
                await pacer.wait(self.runner.monotonic() + 0.01)
            self.assertEqual(caught.exception.reason, "model_deadline")
        asyncio.run(run())

    def test_local_pacing_expiry_is_not_a_transport_outage(self):
        async def complete(_messages, _tools):
            raise self.runner.ChatFailed('model_deadline', 'local pacing window elapsed')
        endpoint = authored_endpoint('fixture', 'model', complete, tool_owner=e01_tools)
        observed = self.runner._ObservedCall(endpoint, (), capture_model_output=False)
        with self.assertRaises(self.runner.ChatFailed):
            asyncio.run(observed.complete([], endpoint.tools, not_after=9999999999))
        self.assertIsNone(observed.transport_failure)

    def test_failed_model_retirement_still_joins_the_run(self):
        async def run():
            joined = asyncio.Event()
            async def work():
                await asyncio.sleep(0)
                joined.set()
            owner = SimpleNamespace(retire=AsyncMock(side_effect=RuntimeError('retirement failed')),
                                    retirement_confirmed=False)
            task = asyncio.create_task(work())
            with self.assertRaises(BaseExceptionGroup):
                await self.runner._settle_interpretation(owner, task)
            self.assertTrue(joined.is_set())
            self.assertTrue(task.done())
        asyncio.run(run())

    def test_endpoint_check_rejects_unconfirmed_retirement(self):
        carrier = SimpleNamespace(complete=AsyncMock(return_value={}), retire=AsyncMock(),
                                  retirement_confirmed=False)
        endpoint = SimpleNamespace(factory=lambda **_kwargs: carrier, tools=())
        with self.assertRaisesRegex(RuntimeError, 'Cannot confirm model-behavior endpoint retirement'):
            asyncio.run(self.runner._check_endpoint(endpoint))
        carrier.retire.assert_awaited_once()

    def test_diagnostic_capture_is_explicit_and_per_turn(self) -> None:
        assistant_message = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "report_interpretation_problem",
                        "arguments": '{"message":"fixture detail"}',
                    },
                }
            ],
        }

        async def complete(_prompt, _tools):
            return assistant_message

        endpoint = authored_endpoint("fixture", "model", complete, tool_owner=e01_tools)
        hidden = self.runner._ObservedCall(
            endpoint,
            (),
            capture_model_output=False,
        )
        shown = self.runner._ObservedCall(
            endpoint,
            (),
            capture_model_output=True,
        )

        asyncio.run(hidden.complete([], endpoint.tools, not_after=9999999999))
        asyncio.run(shown.complete([], endpoint.tools, not_after=9999999999))

        self.assertEqual(hidden.model_outputs, [])
        self.assertEqual(
            shown.model_outputs,
            [self.runner.json.dumps({"request_messages": [], "assistant_message": assistant_message}, ensure_ascii=False)],
        )

    def test_diagnostic_transcript_preserves_feedback_and_redacts_configured_secret(self):
        key = 'fixture-secret-"quoted"\\path-☃'
        arguments = json.dumps({"value": {"echo": key}, "verbosity": "medium"})
        message = {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function",
            "function": {"name": "submit_interpretation", "arguments": arguments}}]}
        async def complete(_prompt, _tools):
            return message
        endpoint = authored_endpoint("fixture", "model", complete, tool_owner=e01_tools)
        observed = self.runner._ObservedCall(endpoint, ("fixture-secret",), capture_model_output=True, secrets=(key,))
        prompt = [{"role": "tool", "tool_call_id": "call-0", "content": "value and verbosity belong at top-level; " + key}]
        asyncio.run(observed.complete(prompt, endpoint.tools, not_after=9999999999))
        rendered = observed.model_outputs[0]
        self.assertNotIn("fixture-secret", rendered)
        transcript = json.loads(rendered)
        self.assertIn("value and verbosity", transcript["request_messages"][0]["content"])
        self.assertIn("top-level", transcript["request_messages"][0]["content"])
        self.assertIn("submit_interpretation", transcript["assistant_message"]["tool_calls"][0]["function"]["name"])
        self.assertTrue(observed.forbidden_seen)
        prompt[0]["content"] = "mutated later"
        self.assertIn("top-level", observed.model_outputs[0])
        with patch.object(self.runner, "_MAX_TRANSCRIPT_CHARS", 80):
            asyncio.run(observed.complete([{"role": "user", "content": key + " safe text" * 100}], endpoint.tools, not_after=9999999999))
        self.assertLessEqual(len(observed.model_outputs[-1]), 80)
        self.assertIn("[truncated]", observed.model_outputs[-1])
        self.assertNotIn("fixture-secret", observed.model_outputs[-1])

    def test_diagnostic_secret_text_cannot_destroy_transcript_structure(self):
        for credential in ('api_key="fixture-private-value"',
                           'Cookie: session=fixture-private-value',
                           '-----BEGIN PRIVATE KEY-----\nfixture-private-value\n-----END PRIVATE KEY-----'):
            with self.subTest(credential_type=credential.split(":", 1)[0][:12]):
                async def complete(_prompt, _tools):
                    return {"role": "assistant", "content": "safe reason; " + credential}
                endpoint = authored_endpoint("fixture", "model", complete, tool_owner=e01_tools)
                observed = self.runner._ObservedCall(endpoint, (), capture_model_output=True)
                asyncio.run(observed.complete([{"role": "tool", "content": "repair; " + credential}], endpoint.tools, not_after=9999999999))
                rendered = observed.model_outputs[0]
                self.assertNotIn("fixture-private-value", rendered)
                transcript = json.loads(rendered)
                self.assertIn("safe reason", transcript["assistant_message"]["content"])
                self.assertIn("repair", transcript["request_messages"][0]["content"])

    def test_diagnostic_transcript_retains_request_before_transport_failure(self):
        async def complete(_prompt, _tools):
            raise self.runner.ChatFailed("exchange_failed", "request failed")
        endpoint = authored_endpoint("fixture", "model", complete, tool_owner=e01_tools)
        observed = self.runner._ObservedCall(endpoint, (), capture_model_output=True, secrets=("fixture-secret",))
        with self.assertRaises(self.runner.ChatFailed):
            asyncio.run(observed.complete([{"role": "tool", "content": "repair reason fixture-secret"}], endpoint.tools, not_after=9999999999))
        self.assertEqual(observed.transport_failure, "exchange_failed")
        self.assertEqual(len(observed.model_outputs), 1)
        self.assertIn("repair reason", observed.model_outputs[0])
        self.assertNotIn("fixture-secret", observed.model_outputs[0])

    def test_command_line_defaults_to_model_output_with_explicit_quiet_mode(
        self,
    ) -> None:
        base_arguments = [
            str(RUNNER_PATH),
            "--implementation",
            "e01",
            "--config-dir",
            "/fixture",
        ]
        with patch.object(sys, "argv", base_arguments):
            self.assertTrue(self.runner._arguments().show_model_output)
            self.assertFalse(self.runner._arguments().continue_on_transport_failure)
        with patch.object(sys, "argv", [*base_arguments, "--continue-on-transport-failure"]):
            self.assertTrue(self.runner._arguments().continue_on_transport_failure)
        with patch.object(sys, "argv", [*base_arguments, "--hide-model-output"]):
            self.assertFalse(self.runner._arguments().show_model_output)

    def test_interpretation_timeout_is_bounded(self):
        base = [str(RUNNER_PATH), "--implementation", "e02", "--list"]
        with patch.object(sys, "argv", base):
            self.assertEqual(self.runner._arguments().interpretation_timeout_seconds, 240)
        for value in ("0", "3601", "nan", "1.5"):
            with self.subTest(value=value), patch.object(sys, "argv", [*base, "--interpretation-timeout-seconds", value]), self.assertRaises(SystemExit):
                self.runner._arguments()

    def test_listing_with_endpoint_does_not_load_configuration_or_execute_models(self) -> None:
        output = io.StringIO()
        with patch.object(sys, "argv", [str(RUNNER_PATH), "--implementation", "g01",
                                       "--list", "--endpoint", "unknown"]), \
             patch.object(self.runner, "load_openai_chat_endpoint_specs") as load, \
             patch.object(self.runner, "_run") as run, redirect_stdout(output):
            result = self.runner.main()
        self.assertEqual(result, 0)
        load.assert_not_called()
        run.assert_not_called()
        self.assertIn("SUMMARY implementation=g01 ", output.getvalue())

    def test_only_the_exact_selected_endpoint_spec_is_bound(self) -> None:
        """Prove selection before transport, not real model behavior."""

        selected = SimpleNamespace(endpoint=SimpleNamespace(configuration_id="gemma", model="gemma-4-12b", api_key="fixture-key", reasoning_effort=None), trust=None)
        other = SimpleNamespace(endpoint=SimpleNamespace(configuration_id="other", model="gemma-4-12b", api_key="other-fixture-key", reasoning_effort=None), trust=None)
        endpoint = authored_endpoint("gemma", "gemma-4-12b", AsyncMock(), tool_owner=e01_tools)
        release = AsyncMock()
        bound = SimpleNamespace(tools=endpoint.tools, secrets=(), retire=release)
        check = AsyncMock(return_value=self.runner._EndpointCheck(duration_ms=1, transport_failure=None))
        observe = AsyncMock(return_value=self.runner._Observation(
            action="report_input_problem", constructor_attempts=0, constructor_rejections=0,
            duration_ms=1, injected_rejections=0, message=None, model_outputs=(),
            passed=True, reason="ok", transport_failure=None, turns=1, value=None,
        ))
        evaluations = self.runner._select_evaluations(
            self.runner._load_corpus(), "g01", case_id="g01__empty_smiles", mode="normal",
        )
        with patch.object(self.runner, "load_openai_chat_endpoint_specs", return_value=(other, selected)), \
             patch.object(self.runner, "bind_openai_chat_endpoints", return_value=bound) as bind, \
             patch.object(self.runner, "_check_endpoint", check), \
             patch.object(self.runner, "_observe", observe), redirect_stdout(io.StringIO()):
            result = asyncio.run(self.runner._run(
                binding=self.runner._binding("g01"), config_dir=Path("/unused"),
                evaluations=evaluations, repeats=1, show_model_output=False, endpoint_id="gemma",
            ))
        self.assertEqual(result, 0)
        self.assertEqual(bind.call_args.args[0], (selected,))

    def test_unknown_endpoint_or_model_alias_is_rejected_before_http_activation(self) -> None:
        specs = (SimpleNamespace(endpoint=SimpleNamespace(configuration_id="gemma", model="gemma-4-12b", api_key="fixture-key", reasoning_effort=None), trust=None),)
        for selector in ("unknown", "gemma-4-12b", ""):
            with self.subTest(selector=selector), \
                 patch.object(self.runner, "load_openai_chat_endpoint_specs", return_value=specs), \
                 patch.object(self.runner, "bind_openai_chat_endpoints") as bind, \
                 patch.object(self.runner, "_check_endpoint", AsyncMock()) as check, \
                 patch.object(self.runner, "_observe", AsyncMock()) as observe:
                with self.assertRaisesRegex(ValueError, "no endpoint requests were sent"):
                    asyncio.run(self.runner._run(
                        binding=self.runner._binding("g01"), config_dir=Path("/unused"),
                        evaluations=(), repeats=1, show_model_output=False, endpoint_id=selector,
                    ))
                bind.assert_not_called()
                check.assert_not_awaited()
                observe.assert_not_awaited()

    def test_quiet_mode_suppresses_endpoint_diagnostics(self) -> None:
        scenarios = {
            scenario.identifier: scenario for scenario in self.runner._load_corpus()
        }
        variant = scenarios["acetone__clear_prose"].variants["e01"]
        expected = variant.expected
        self.assertIsNotNone(expected)
        value = self.runner.E01InterpretationCapability().construct_interpretation(
            expected.as_json_dict()
        )
        evaluation = self.runner._Evaluation(mode="normal", variant=variant)
        endpoint = authored_endpoint("fixture", "model", AsyncMock(), tool_owner=e01_tools)
        events = []

        async def interpret_with_diagnostic(*, report_endpoint_failure, **_kwargs):
            report_endpoint_failure("MODEL_DIAGNOSTIC_SENTINEL")
            return SimpleNamespace(value=value, verbosity=self.runner.ResultVerbosity.MEDIUM)

        loaded_logging = SimpleNamespace(emit=events.append)
        with (
            patch.object(
                self.runner,
                "interpret",
                side_effect=interpret_with_diagnostic,
            ),
            patch.object(
                self.runner.ProviderEventLogging,
                "load",
                return_value=loaded_logging,
            ) as load_logging,
        ):
            quiet = asyncio.run(
                self.runner._observe(
                    endpoint=endpoint,
                    evaluation=evaluation,
                    binding=self.runner._binding("e01"),
                    show_model_output=False,
                )
            )
            verbose = asyncio.run(
                self.runner._observe(
                    endpoint=endpoint,
                    evaluation=evaluation,
                    binding=self.runner._binding("e01"),
                    show_model_output=True,
                )
            )

        self.assertTrue(quiet.passed)
        self.assertTrue(verbose.passed)
        load_logging.assert_called_once_with()
        self.assertEqual(events, ["MODEL_DIAGNOSTIC_SENTINEL"])

    def test_transport_failure_retires_only_its_endpoint(self) -> None:
        scenarios = self.runner._load_corpus()
        evaluations = self.runner._select_evaluations(
            scenarios,
            "e01",
            case_id="acetone__clear_prose",
            mode="normal",
        )
        evaluations = (
            self.runner._Evaluation(
                mode=evaluations[0].mode,
                variant=replace(
                    evaluations[0].variant,
                    source_text="SOURCE_TEXT_SENTINEL",
                ),
            ),
        )
        endpoints = (
            authored_endpoint("first", "model-a", AsyncMock(), tool_owner=e01_tools),
            authored_endpoint("second", "model-b", AsyncMock(), tool_owner=e01_tools),
            authored_endpoint("third", "model-c", AsyncMock(), tool_owner=e01_tools),
        )

        joined = False

        async def retire() -> None:
            nonlocal joined
            joined = True

        calls: list[str] = []

        async def observe(*, endpoint, show_model_output, **_kwargs):
            calls.append(endpoint.configuration_id)
            transport_failure = (
                "request_failed" if endpoint.configuration_id == "first" else None
            )
            return self.runner._Observation(
                action="unavailable" if transport_failure else "submit_interpretation",
                constructor_attempts=0,
                constructor_rejections=0,
                duration_ms=1,
                injected_rejections=0,
                message="REPORT_BODY_SENTINEL",
                model_outputs=(
                    ("MODEL_OUTPUT_SENTINEL",) if show_model_output else ()
                ),
                passed=transport_failure is None,
                reason=(
                    "transport_request_failed" if transport_failure else "ok"
                ),
                transport_failure=transport_failure,
                turns=1,
                value=None,
            )

        async def check_endpoint(endpoint):
            return self.runner._EndpointCheck(
                duration_ms=1,
                transport_failure=(
                    "request_failed"
                    if endpoint.configuration_id == "third"
                    else None
                ),
            )

        bound = SimpleNamespace(tools=endpoints[0].tools, secrets=(), retire=retire)
        specs = tuple(SimpleNamespace(endpoint=SimpleNamespace(configuration_id=item.configuration_id,
            model=item.model, api_key="fixture-key", reasoning_effort=None), trust=None) for item in endpoints)
        binding = self.runner._binding("e01")
        output = io.StringIO()
        with (
            patch.object(
                self.runner,
                "load_openai_chat_endpoint_specs",
                return_value=specs,
            ),
            patch.object(
                self.runner,
                "bind_openai_chat_endpoints",
                return_value=bound,
            ),
            patch.object(
                self.runner,
                "_check_endpoint",
                side_effect=check_endpoint,
            ),
            patch.object(self.runner, "_observe", side_effect=observe),
            redirect_stdout(output),
        ):
            result = asyncio.run(
                self.runner._run(
                    binding=binding,
                    config_dir=Path("/unused"),
                    evaluations=evaluations,
                    repeats=2,
                    show_model_output=False,
                )
            )
            default_calls = tuple(calls)
            calls.clear()
            diagnostic_output = io.StringIO()
            with redirect_stdout(diagnostic_output):
                diagnostic_result = asyncio.run(
                    self.runner._run(
                        binding=binding,
                        config_dir=Path("/unused"),
                        evaluations=evaluations,
                        repeats=2,
                        show_model_output=True,
                    )
                )
            diagnostic_calls = tuple(calls)
            calls.clear()
            continued_output = io.StringIO()
            with redirect_stdout(continued_output):
                continued_result = asyncio.run(self.runner._run(
                    binding=binding, config_dir=Path("/unused"), evaluations=evaluations,
                    repeats=2, show_model_output=False, continue_on_transport_failure=True,
                ))
            continued_calls = tuple(calls)

        self.assertEqual(result, 1)
        self.assertEqual(diagnostic_result, 1)
        self.assertEqual(default_calls, ("first", "second", "second"))
        self.assertEqual(diagnostic_calls, default_calls)
        self.assertEqual(continued_calls, ("first", "first", "second", "second", "third", "third"))
        self.assertEqual(continued_result, 1)
        self.assertIn("endpoint_check_failures=1", continued_output.getvalue())
        self.assertIn("executed=6 behavior_failures=2 unexecuted=0", continued_output.getvalue())
        self.assertTrue(joined)
        self.assertIn("endpoint_check_failures=1", output.getvalue())
        self.assertIn("executed=3 behavior_failures=1 unexecuted=3", output.getvalue())
        self.assertNotIn("SOURCE_TEXT_SENTINEL", output.getvalue())
        self.assertNotIn("REPORT_BODY_SENTINEL", output.getvalue())
        self.assertNotIn("MODEL_OUTPUT_SENTINEL", output.getvalue())
        self.assertIn("MODEL_OUTPUT_SENTINEL", diagnostic_output.getvalue())


if __name__ == "__main__":
    unittest.main()
