"""Keep exhaustive campaign semantics in their owning test modules."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).parents[1]
if (ROOT / "tests").is_dir():
    TEST_ROOT = ROOT / "tests"
else:
    TEST_ROOT = ROOT


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _tree(path: Path) -> ast.Module:
    return ast.parse(_read(path))


def _test_files() -> tuple[Path, ...]:
    return tuple(sorted(TEST_ROOT.glob("unit/**/*.py"))) + tuple(
        sorted(TEST_ROOT.glob("integration/**/*.py"))
    )


class LifecycleTestOwnershipTests(unittest.TestCase):
    def test_direct_campaign_operations_have_exact_owners(self) -> None:
        expected_owners = {
            "execute_analysis_until_available": {"test_analysis_execution.py"},
            "begin_attempt_observation": {"test_attempt_observation.py"},
            "retain_and_deliver_terminal_command": {"test_terminal_delivery.py"},
            "deliver_retained_terminal_intent": {"test_terminal_delivery.py"},
        }
        found: dict[str, set[str]] = {
            name: set() for name in expected_owners
        }
        for path in _test_files():
            for node in ast.walk(_tree(path)):
                if not isinstance(node, ast.Call):
                    continue
                name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else node.func.attr
                    if isinstance(node.func, ast.Attribute)
                    else None
                )
                if name in found:
                    found[name].add(path.name)
        for name, owners in expected_owners.items():
            self.assertEqual(found[name], owners, (name, found[name]))

    def test_run_one_coordination_classes_are_real(self) -> None:
        path = TEST_ROOT / "integration" / "test_run_one.py"
        tree = _tree(path)
        classes = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and any(
                isinstance(base, ast.Attribute)
                and base.attr == "IsolatedAsyncioTestCase"
                for base in node.bases
            )
        }
        expected_classes = {
            "RunOneAdmissionTests",
            "RunOneCoordinationTests",
            "RunOneAuthorizationTests",
            "RunOneBoundaryTests",
        }
        self.assertEqual(set(classes), expected_classes)
        self.assertNotIn("RunOneLifecycleTests", classes)

        # Behavioral test names are deliberately not inventoried here. The
        # behavioral suites own those semantics; this repository check owns
        # only the architectural grouping and campaign boundary.
        for name, node in classes.items():
            docstring = ast.get_docstring(node)
            self.assertIsNotNone(docstring, name)
            assert docstring is not None
            self.assertFalse(docstring.startswith("Reserved"), name)
            methods = {
                item.name
                for item in node.body
                if isinstance(item, (ast.AsyncFunctionDef, ast.FunctionDef))
                and item.name.startswith("test_")
            }
            self.assertTrue(methods, name)

        module_helpers = [
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "_run_one"
        ]
        self.assertEqual(len(module_helpers), 1)
        self.assertNotIn("self._run_one", _read(path))

    def test_focused_fakes_expose_only_campaign_ports(self) -> None:
        analysis = _read(TEST_ROOT / "unit" / "test_analysis_execution.py")
        observation = _read(TEST_ROOT / "unit" / "test_attempt_observation.py")
        terminal = _read(TEST_ROOT / "unit" / "test_terminal_delivery.py")
        self.assertNotIn("ProviderProtocolClient", analysis)
        for method in (
            "read_job_input",
            "start_attempt",
            "read_execution_attempt",
            "complete_attempt",
            "fail_attempt",
        ):
            self.assertNotIn(f"def {method}", analysis)
        for method in (
            "read_job_input",
            "start_attempt",
            "report_attempt_progress",
            "complete_attempt",
            "fail_attempt",
        ):
            self.assertNotIn(f"def {method}", observation)
        for method in ("read_job_input", "start_attempt", "report_attempt_progress"):
            self.assertNotIn(f"def {method}", terminal)


if __name__ == "__main__":
    unittest.main()
