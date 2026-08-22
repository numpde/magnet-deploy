"""Keep feed orchestration independent of selected-Job outcome details."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent


class RunOutcomePostureTests(unittest.TestCase):
    def test_selected_job_uses_terminal_membership_authorities(self) -> None:
        controller_tree = _parse(_PROVIDER_ROOT / "controller.py")
        outcome_aliases = {
            alias.asname or alias.name
            for node in controller_tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "magnet_provider.run_outcome"
        }
        self.assertEqual(len(outcome_aliases), 1)
        outcome_alias = next(iter(outcome_aliases))
        selected = _function(
            controller_tree,
            "run_selected_job",
        )
        calls = {
            node.func.attr
            for node in ast.walk(selected)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == outcome_alias
        }
        self.assertTrue(
            {
                "is_authoritative_terminal_outcome",
                "is_terminal_delivery_uncertainty",
                "is_reconciliation_evidence",
            }
            <= calls
        )

    def test_outcome_module_does_not_depend_on_lifecycle_owners(self) -> None:
        imported = {
            module
            for module in _imported_modules(
                _parse(_PROVIDER_ROOT / "run_outcome.py")
            )
            if module.startswith("magnet_provider.")
        }
        self.assertFalse(
            imported
            & {
                "magnet_provider.analysis_lane_control",
                "magnet_provider.analysis_execution",
                "magnet_provider.analysis_lane",
                "magnet_provider.analysis_lane_hold",
                "magnet_provider.analysis_lane_service",
                "magnet_provider.analysis_processor_readiness",
                "magnet_provider.analysis_runtime",
                "magnet_provider.attempt_observation",
                "magnet_provider.controller",
                "magnet_provider.job_feed",
                "magnet_provider.provider_attempt_recovery",
                "magnet_provider.provider_process",
                "magnet_provider.provider_supervision",
                "magnet_provider.terminal_delivery",
            }
        )


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    matches = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one function {name}, found {len(matches)}")
    return matches[0]


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported
