"""Keep exhaustive campaign semantics in their owning test modules."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).parents[1]
if (ROOT / "tests").is_dir():
    UNIT = ROOT / "tests" / "unit"
    INTEGRATION = ROOT / "tests" / "integration"
else:
    UNIT = ROOT / "unit"
    INTEGRATION = ROOT / "integration"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


class LifecycleTestOwnershipTests(unittest.TestCase):
    def test_direct_campaign_operations_have_one_test_owner(self) -> None:
        owners = {
            "execute_analysis_until_available": "test_analysis_execution.py",
            "begin_attempt_observation": "test_attempt_observation.py",
            "resolve_completion_conflict_as_job_cancellation": (
                "test_attempt_observation.py"
            ),
            "retain_and_deliver_terminal_command": "test_terminal_delivery.py",
            "deliver_retained_terminal_intent": "test_terminal_delivery.py",
        }
        for operation, owner in owners.items():
            for path in (UNIT / owner, INTEGRATION / "test_run_one.py"):
                calls = [
                    node
                    for node in ast.walk(_tree(path))
                    if isinstance(node, ast.Call)
                    and (
                        isinstance(node.func, ast.Name)
                        and node.func.id == operation
                        or isinstance(node.func, ast.Attribute)
                        and node.func.attr == operation
                    )
                ]
                if path.name == owner:
                    self.assertTrue(calls, (operation, path))
                else:
                    self.assertFalse(calls, (operation, path))

    def test_run_one_has_the_four_controller_test_classes(self) -> None:
        tree = _tree(INTEGRATION / "test_run_one.py")
        source = (INTEGRATION / "test_run_one.py").read_text()
        self.assertNotIn("_drifting_progress_response", source)
        names = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef)
        }
        self.assertEqual(
            names & {
                "RunOneAdmissionTests",
                "RunOneCoordinationTests",
                "RunOneAuthorizationTests",
                "RunOneBoundaryTests",
                "RunOneLifecycleTests",
            },
            {
                "RunOneAdmissionTests",
                "RunOneCoordinationTests",
                "RunOneAuthorizationTests",
                "RunOneBoundaryTests",
            },
        )

    def test_focused_fakes_expose_only_the_campaign_ports(self) -> None:
        analysis_source = (UNIT / "test_analysis_execution.py").read_text()
        observation_source = (UNIT / "test_attempt_observation.py").read_text()
        terminal_source = (UNIT / "test_terminal_delivery.py").read_text()
        self.assertNotIn("ProviderProtocolClient", analysis_source)
        for method in ("read_job_input", "start_attempt", "read_execution_attempt", "complete_attempt", "fail_attempt"):
            self.assertNotIn(f"def {method}", analysis_source)
        for method in ("read_job_input", "start_attempt", "report_attempt_progress", "complete_attempt", "fail_attempt"):
            self.assertNotIn(f"def {method}", observation_source)
        for method in ("read_job_input", "start_attempt", "report_attempt_progress"):
            self.assertNotIn(f"def {method}", terminal_source)


if __name__ == "__main__":
    unittest.main()
