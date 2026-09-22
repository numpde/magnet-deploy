from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


RUNNER_PATH = Path(
    "/test-suites/model_behavior/run_e02_interpreter.py"
)


class E02ModelBehaviorRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        spec = importlib.util.spec_from_file_location(
            "e02_model_behavior_runner",
            RUNNER_PATH,
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {RUNNER_PATH}")
        cls.runner = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.runner
        spec.loader.exec_module(cls.runner)

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("e02_model_behavior_runner", None)

    def test_fixture_values_follow_current_e02_contract(self) -> None:
        cases = self.runner._load_fixture()
        submitted = tuple(case for case in cases if case.expected is not None)

        self.assertEqual(
            [case.identifier for case in cases],
            [
                "negative_zero_shift",
                "zero_shift",
                "signed_shifts",
                "zero_j_coupling",
            ],
        )
        for case in submitted:
            with self.subTest(case=case.identifier):
                interpreted = self.runner.InterpretationCapability().construct_interpretation(
                    case.expected.as_json_dict()
                )
                self.assertEqual(
                    interpreted.as_json_dict(),
                    case.expected.as_json_dict(),
                )

    def test_fixture_covers_zero_and_signed_shifts(self) -> None:
        cases = {
            case.identifier: case for case in self.runner._load_fixture()
        }
        negative_zero = cases["negative_zero_shift"].expected
        signed = cases["signed_shifts"].expected

        self.assertIsNotNone(negative_zero)
        self.assertEqual(negative_zero.spectra[1].peaks[1].shift_lo, 0.0)
        self.assertIsNotNone(signed)
        self.assertLess(signed.spectra[1].peaks[0].shift_lo, 0.0)
        self.assertGreater(signed.spectra[1].peaks[1].shift_lo, 0.0)
        self.assertIn(
            "13C NMR (151 MHz, CDCl3) δ 19.09, -0.00",
            cases["negative_zero_shift"].source_text,
        )
        self.assertIn(
            "13C NMR (151 MHz, CDCl3) δ 19.09, 0.00",
            cases["zero_shift"].source_text,
        )
        self.assertIn("-2.00", cases["signed_shifts"].source_text)
        self.assertIn("+7.00", cases["signed_shifts"].source_text)
        self.assertEqual(
            cases["zero_j_coupling"].action,
            "report_input_problem",
        )
        self.assertIsNone(cases["zero_j_coupling"].expected)
        self.assertIn("J = 0.0 Hz", cases["zero_j_coupling"].source_text)


if __name__ == "__main__":
    unittest.main()
