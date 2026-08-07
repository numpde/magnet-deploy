"""Keep paced readiness separate from the immediate Attempt-start gate."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_ROOT = Path(magnet_provider.__file__).resolve().parent
_READINESS = _ROOT / "analysis_processor_readiness.py"
_CONTROLLER = _ROOT / "controller.py"
_LANE = _ROOT / "analysis_lane_service.py"


class AnalysisProcessorReadinessPostureTests(unittest.TestCase):
    def test_paced_readiness_has_one_declaration_owner(self) -> None:
        owners = [
            path.name
            for path in _ROOT.glob("*.py")
            if any(
                isinstance(node, ast.AsyncFunctionDef)
                and node.name == "wait_for_processor_ready"
                for node in _parse(path).body
            )
        ]
        self.assertEqual(owners, ["analysis_processor_readiness.py"])

    def test_lane_and_selected_job_owner_use_the_shared_campaign(self) -> None:
        for path in (_LANE, _CONTROLLER):
            tree = _parse(path)
            imports = {
                alias.name: alias.asname
                for node in tree.body
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            with self.subTest(path=path.name):
                self.assertEqual(
                    imports.get("magnet_provider.analysis_processor_readiness"),
                    "_processor_readiness",
                )
                self.assertTrue(
                    any(
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "_processor_readiness"
                        and node.func.attr == "wait_for_processor_ready"
                        for node in ast.walk(tree)
                    )
                )

    def test_only_attempt_transition_keeps_an_immediate_readiness_check(self) -> None:
        lane_tree = _parse(_LANE)
        readiness_tree = _parse(_READINESS)
        controller_tree = _parse(_CONTROLLER)

        self.assertEqual(_ensure_ready_calls(lane_tree), 0)
        self.assertEqual(_ensure_ready_calls(readiness_tree), 1)
        self.assertEqual(_ensure_ready_calls(controller_tree), 1)

        lifecycle = next(
            node
            for node in controller_tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_run_one_lifecycle"
        )
        self.assertEqual(_ensure_ready_calls(lifecycle), 1)
        source = ast.unparse(lifecycle)
        self.assertLess(source.index("ensure_ready"), source.index("start_attempt"))

    def test_readiness_campaign_has_no_attempt_mutation_capability(self) -> None:
        tree = _parse(_READINESS)
        source = _READINESS.read_text(encoding="utf-8")
        self.assertNotIn("ProviderProtocolClient", source)
        self.assertNotIn("start_attempt", source)
        self.assertNotIn("read_job_input", source)
        self.assertNotIn("terminal_intent", source)
        imported = _imported_modules(tree)
        self.assertNotIn("magnet_provider.controller", imported)
        self.assertNotIn("magnet_provider.terminal_delivery", imported)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _ensure_ready_calls(tree: ast.AST) -> int:
    return sum(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "ensure_ready"
        for node in ast.walk(tree)
    )


def _imported_modules(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported


if __name__ == "__main__":
    unittest.main()
