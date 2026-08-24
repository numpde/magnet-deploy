from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import unittest


RUNNER_PATH = Path(
    "/test-suites/model_behavior/run_e01_interpreter.py"
)


class E01ModelBehaviorRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "e01_model_behavior_runner",
            RUNNER_PATH,
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {RUNNER_PATH}")
        cls.runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.runner
        spec.loader.exec_module(cls.runner)

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("e01_model_behavior_runner", None)

    def test_fixture_and_comparison_follow_current_e01_contract(self) -> None:
        for molecule in self.runner._load_fixture():
            with self.subTest(molecule=molecule.identifier):
                self.assertNotIn("H", molecule.expected.atom_counts)
                interpreted = (
                    self.runner.E01InterpretationCapability()
                    .construct_interpretation(
                        molecule.expected.as_json_dict()
                    )
                )
                self.assertTrue(
                    self.runner._same_value(interpreted, molecule.expected)
                )

    def test_forced_repair_retains_the_wrapped_first_value(self) -> None:
        molecule = self.runner._load_fixture()[0]
        capability = self.runner._RejectFirstValid(
            self.runner.E01InterpretationCapability()
        )

        with self.assertRaises(self.runner.InterpreterProtocolError):
            capability.construct_interpretation(
                molecule.expected.as_json_dict()
            )

        self.assertIsNotNone(capability.first_value)
        self.assertTrue(
            self.runner._same_value(
                capability.first_value,
                molecule.expected,
            )
        )

    def test_diagnostic_capture_is_explicit_and_serializes_each_turn(self) -> None:
        assistant_message = {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "report_input_problem",
                        "arguments": '{"message":"fixture detail"}',
                    },
                }
            ],
        }

        async def call(_prompt):
            return self.runner.InterpreterTurn(
                assistant_message=assistant_message,
                invocation=None,
                tool_call_ids=("call-1",),
            )

        endpoint = self.runner.InterpreterEndpoint(
            "fixture",
            "fixture-model",
            call,
        )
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

        asyncio.run(hidden([]))
        asyncio.run(shown([]))

        self.assertEqual(hidden.model_outputs, [])
        self.assertEqual(
            shown.model_outputs,
            [self.runner.json.dumps(assistant_message, ensure_ascii=False)],
        )

    def test_evaluation_selectors_bound_a_diagnostic_run(self) -> None:
        molecules = self.runner._load_fixture()

        normal = tuple(
            self.runner._evaluation_runs(
                molecules,
                1,
                molecule_id="acetone",
                case_id="clear_prose",
                mode="normal",
            )
        )
        forced_repair = tuple(
            self.runner._evaluation_runs(
                molecules,
                1,
                molecule_id="acetone",
                case_id="clear_prose",
                mode="forced_repair",
            )
        )

        self.assertEqual(len(normal), 1)
        self.assertFalse(normal[0][3])
        self.assertEqual(len(forced_repair), 1)
        self.assertTrue(forced_repair[0][3])


if __name__ == "__main__":
    unittest.main()
