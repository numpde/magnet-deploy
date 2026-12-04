"""Keep Magnet's input and public report meaning across the SDK migration."""

import json
from pathlib import Path
from copy import deepcopy
from time import monotonic
import unittest
from typing import cast
from unittest.mock import AsyncMock, patch
from nmr_diagnostics import DiagnosticError, Sensitivity, render
from provider_core.analysis_calls import AnalysisCalls
from provider_core.diagnostic_reporting import capture_diagnostic
from provider_core.contribution_errors import ScientificRejection
from provider_core.conversation import ToolRejected
from provider_core.interpreter_settings import InterpreterSettings, ManagedInterpreter
from provider_core.interpreter import Document, ModelReportedInterpretationProblem, ToolDispatch
from magnet_provider.generation_result import GenerationResultTooLarge

from provider_core.result_verbosity import ResultVerbosity
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS
from magnet_provider.interpretation import Interpreted, interpret, tools as interpretation_tools
from magnet_provider.scientific_generation import Candidate, Generation, RejectionCode
from magnet_provider_bindings.e_01_jvae_nmrexp import application as e01
from magnet_provider_bindings.e_02_ch_nmrexp import application as e02
from magnet_provider_bindings.g_01_nmr_forward import application as g01


class ScientificApplicationTests(unittest.IsolatedAsyncioTestCase):
    async def report_problem(self, arguments: object) -> None:
        """Invoke the provider dispatch with a controlled model tool report."""

        interpreter = AsyncMock(spec=ManagedInterpreter)

        async def report(*, dispatch: ToolDispatch, **_request: object) -> None:
            await dispatch("report_interpretation_problem", cast("Document", arguments), not_after=1)

        interpreter.run.side_effect = report

        with patch.object(Path, "read_text", return_value="Reviewed prompt"):
            await interpret(
                interpreter,
                AsyncMock(),
                "source",
                require_execution=lambda: None,
                endpoints=(),
                prompt=Path("prompt.md"),
                tools=(),
                construct_input=lambda value: value,
                validate_method=None,
            )

    async def test_reported_problem_keeps_original_classified_explanation(self) -> None:
        """Configured diagnostics retain the explanation while public text excludes it."""

        credential_canary = "PRIVATE_MAGNET_MODEL_KEY"
        message = "The signal at 7.26 ppm has no assigned multiplicity. " + credential_canary

        with self.assertRaises(ModelReportedInterpretationProblem) as caught:
            await self.report_problem({"message": message})

        self.assertIsInstance(caught.exception.__cause__, DiagnosticError)

        self.assertEqual(message, caught.exception.model_summary)

        diagnostic = capture_diagnostic(caught.exception, diagnostic_secrets=(credential_canary,))
        operator = render(diagnostic, allowed=frozenset({Sensitivity.PUBLIC, Sensitivity.EXTERNAL}))
        public = render(diagnostic, allowed=frozenset({Sensitivity.PUBLIC}))

        self.assertEqual("DiagnosticError", diagnostic.cause.error_type)
        self.assertIn("7.26 ppm", operator)
        self.assertNotIn(credential_canary, operator)
        self.assertNotIn("7.26 ppm", public)
        self.assertIn("Interpreter reported", public)

    async def test_report_explanation_is_available_only_through_history_read(self) -> None:
        explanation = "FOREIGN_SOURCE_CANARY lacks a source-supported assignment."

        class Endpoint:
            identity = b"{}"
            retirement_confirmed = True

            def __init__(self, *responses):
                self.responses = iter(responses)
                self.requests = []
                self.retired = False

            async def complete(self, messages, _tools, *, not_after):
                self.requests.append(deepcopy(messages))

                return next(self.responses)

            async def retire(self):
                self.retired = True

        def tool_call(name, arguments, identity):
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": identity,
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)},
                    }
                ],
            }

        first = Endpoint(tool_call("report_interpretation_problem", {"message": explanation}, "report"))

        second = Endpoint(
            tool_call("read_interpretation_records", {"records": [{"ref": "record-1"}]}, "read"),
            tool_call(
                "submit_interpretation",
                {"value": {"smiles": "CCO", "solvent": "CDCl3"}, "verbosity": "medium"},
                "submit",
            ),
        )

        policy = {
            "interpretation_budget_seconds": 5,
            "end_model_visit_after_turns": 4,
            "end_model_visit_after_rejections": 2,
            "total_http_attempts_per_turn": 1,
            "connection_timeout_seconds": 1,
            "retain_history_up_to_bytes": 262144,
            "retain_history_up_to_records": 12,
            "reject_combined_messages_and_tools_over_bytes": 524288,
        }

        settings = InterpreterSettings(
            (lambda **_settings: first, lambda **_settings: second),
            policy=policy,
            secrets=(),
        )

        calls = AsyncMock(spec=AnalysisCalls)

        definitions = interpretation_tools(
            schema={},
            description="submit an interpretation",
            problem_description="report an interpretation limitation",
            strict=True,
        )

        with patch.object(Path, "read_text", return_value="Reviewed prompt"):
            result = await interpret(
                settings.new_interpreter(),
                calls,
                "CURRENT_SOURCE_CANARY",
                require_execution=lambda: None,
                endpoints=(
                    {"configuration_id": "first", "model": "model-a"},
                    {"configuration_id": "second", "model": "model-b"},
                ),
                prompt=Path("prompt.md"),
                tools=definitions,
                construct_input=lambda value: value,
                validate_method=None,
            )

        self.assertEqual("model-b", result.provenance["model"])
        self.assertEqual(2, len(second.requests))
        self.assertNotIn(explanation, json.dumps(second.requests[0]))
        self.assertIn(explanation, json.dumps(second.requests[1]))
        self.assertTrue(first.retired)
        self.assertTrue(second.retired)

    async def test_malformed_problem_report_is_a_correctable_tool_rejection(self) -> None:
        for arguments in (
            None,
            [],
            {},
            {"message": 7},
            {"message": ""},
            {"message": "   "},
            {"message": "x" * (MAX_FAILURE_MESSAGE_CHARS + 1)},
            {"message": "bad\0message"},
            {"message": "bad\ud800message"},
            {"message": "valid", "extra": "ignored"},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ToolRejected):
                await self.report_problem(arguments)

    def test_problem_report_schema_exposes_the_admitted_text_bound(self) -> None:
        declarations = interpretation_tools(schema={}, description="submit", problem_description="report", strict=True)
        report = declarations[1]["function"]["parameters"]

        self.assertEqual(["message"], report["required"])
        self.assertFalse(report["additionalProperties"])
        self.assertEqual(1, report["properties"]["message"]["minLength"])
        self.assertEqual(MAX_FAILURE_MESSAGE_CHARS, report["properties"]["message"]["maxLength"])

    async def test_scientific_refusal_gives_owned_correction_without_disclosing_foreign_prose(self):
        calls = AsyncMock(spec=AnalysisCalls)
        refusal = ScientificRejection(RejectionCode.INPUT_REJECTED, "private-spectrum-sentinel")
        calls.invoke.side_effect = refusal
        interpreter = AsyncMock(spec=ManagedInterpreter)

        async def submit(**request):
            return await request["dispatch"](
                "submit_interpretation",
                {"value": {}, "verbosity": "max"},
                not_after=1,
            )

        interpreter.run.side_effect = submit

        with (
            patch.object(Path, "read_text", return_value="Reviewed prompt"),
            self.assertRaises(ToolRejected) as rejected,
        ):
            await interpret(
                interpreter,
                calls,
                "source",
                require_execution=lambda: None,
                endpoints=(),
                prompt=Path("prompt.md"),
                tools=(),
                construct_input=lambda value: value,
                validate_method=e01.scientific.Inference.validate,
            )

        self.assertIs(rejected.exception.__cause__, refusal)
        diagnostic = rejected.exception.retained_diagnostic()
        visible = render(diagnostic, allowed=frozenset({Sensitivity.PUBLIC}))

        self.assertIn("loaded scientific model rejected", visible)
        self.assertNotIn("private-spectrum-sentinel", visible)
        self.assertEqual(diagnostic.cause.error_type, "ScientificRejection")

    async def test_g01_report_keeps_atom_correspondence_decimal_text_and_verbosity(self):
        prediction = g01.scientific.Prediction(
            "[CH3:0][OH:1]",
            (2, 3, 4),
            (1.2, -0.0, 0.00001),
            ((7.0,), (), ()),
            ((1.0,), (), ()),
            ("d", "s", "s"),
            (0,),
            (50.25,),
        )

        calls = AsyncMock()
        calls.invoke.return_value = prediction
        value = ForwardInput("CO", "CDCl3", "CDCl3")

        for level in ResultVerbosity:
            interpreted = Interpreted(value, level, {"model": "fixture"})
            result = await g01.calculate(calls, interpreted, attempt_key="attempt-one", require_execution=lambda: None)
            report = json.loads(result.content)

            self.assertEqual(report["prediction"]["h_atom_indices"], [2, 3, 4])
            self.assertEqual(report["prediction"]["h_shifts_ppm"], ["1.2", "0", "0.00001"])
            self.assertEqual(report["prediction"]["c_shifts_ppm"], ["50.25"])
            self.assertEqual(report["provider_attempt_key"], "attempt-one")
            self.assertEqual("h_reported_j_candidates_hz" in report["prediction"], level is not ResultVerbosity.LOW)
            self.assertIs(calls.invoke.call_args.kwargs["scientific_input"], value)

    async def test_generation_preserves_fixed_sampling_seed_and_candidate_order(self):
        value = e01.construct_input(
            {
                "atom_counts": {"C": 2, "H": 6, "O": 1},
                "nmr": {
                    "solvent": "CDCl3",
                    "mhz": 400.0,
                    "peaks": [
                        {"shift_lo": 1.2, "shift_hi": 1.2, "integral": 3.0, "j_vals": [], "multiplicity": "s"},
                    ],
                },
            }
        )

        calls = AsyncMock()

        calls.invoke.return_value = Generation(
            (
                Candidate((1,), ("CO",), -2.0, 1, True),
                Candidate((2,), ("CCO",), -1.0, 1, True),
            )
        )

        interpreted = Interpreted(value, ResultVerbosity.MAX, {"model": "fixture"})
        first = await e01.calculate(calls, interpreted, attempt_key="one", require_execution=lambda: None)
        repeated = await e01.calculate(calls, interpreted, attempt_key="one", require_execution=lambda: None)
        changed = await e01.calculate(calls, interpreted, attempt_key="two", require_execution=lambda: None)

        self.assertEqual(first.content, repeated.content)
        report = json.loads(first.content)

        self.assertEqual([candidate["smiles"] for candidate in report["candidates"]], ["CO", "CCO"])
        self.assertEqual(report["decode"]["num_return_sequences"], 100)
        self.assertEqual(report["decode"]["top_p"], "0.9")
        self.assertNotEqual(report["seed"], json.loads(changed.content)["seed"])

        with patch('magnet_provider.molecular_generation.MAX_REPORT_BYTES', len(first.content)):
            self.assertEqual(
                first.content,
                (await e01.calculate(calls, interpreted, attempt_key="one", require_execution=lambda: None)).content,
            )

        with patch('magnet_provider.molecular_generation.MAX_REPORT_BYTES', len(first.content) - 1):
            with self.assertRaises(GenerationResultTooLarge):
                await e01.calculate(calls, interpreted, attempt_key="one", require_execution=lambda: None)

    def test_interpretation_requires_reported_science_instead_of_filling_missing_values(self):
        with self.assertRaises(ValueError):
            e01.construct_input({"atom_counts": {"C": 1}, "nmr": {"solvent": None, "mhz": None, "peaks": []}})

        with self.assertRaises(ValueError):
            e02.interpretation.InterpretationCapability().construct_interpretation({"atom_inventory": [], "nmr": {}})

        with self.assertRaises(TypeError):
            g01.interpretation._construct_model_input({"smiles": "CO", "solvent": None})

    def test_e02_preserves_labelled_hydrogen_and_refuses_missing_or_model_internal_facts(self):
        spectrum = {
            "mhz": 400.0,
            "solvent": "CDCl3",
            "peaks": [
                {"shift_lo": 1.2, "shift_hi": 1.2, "integral": 1.0, "j_vals": [], "multiplicity": "s"},
            ],
        }

        value = {
            "atom_inventory": [{"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2}],
            "nmr": {"1H": deepcopy(spectrum), "13C": deepcopy(spectrum)},
        }

        admit = e02.interpretation.InterpretationCapability().construct_interpretation

        for hydrogen in (
            {"atomic_number": 1, "isotope": 2, "formal_charge": 0, "count": 1},
            {"atomic_number": 1, "isotope": 0, "formal_charge": 1, "count": 1},
        ):
            supplied = deepcopy(value)

            supplied["atom_inventory"].append(hydrogen)
            self.assertIn(hydrogen, admit(supplied).as_json_dict()["atom_inventory"])

        defects = []

        for nucleus in ("1H", "13C"):
            supplied = deepcopy(value)

            del supplied["nmr"][nucleus]
            defects.append(supplied)

        supplied = deepcopy(value)

        supplied["atom_inventory"].append({"atomic_number": 1, "isotope": 0, "formal_charge": 0, "count": 1})
        defects.append(supplied)
        supplied = deepcopy(value)
        supplied["nmr"]["1H"]["solvent"] = "not_known"

        defects.append(supplied)
        supplied = deepcopy(value)
        supplied["nmr"]["1H"]["peaks"][0]["j_vals"] = [0.0]

        defects.append(supplied)

        for supplied in defects:
            with self.subTest(supplied=supplied), self.assertRaises(ValueError):
                admit(supplied)

    def test_g01_uses_the_same_supported_solvent_for_both_heads(self):
        for solvent in ("CDCl3", "DMSO-d6"):
            value = g01.interpretation._construct_model_input({"smiles": "CO", "solvent": solvent})

            self.assertEqual((value.h_solvent, value.c_solvent), (solvent, solvent))

        for solvent in ("mixed", "DMSO", "unknown"):
            with self.subTest(solvent=solvent), self.assertRaises(ValueError):
                g01.interpretation._construct_model_input({"smiles": "CO", "solvent": solvent})
