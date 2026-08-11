"""Keep feed orchestration independent of selected-Job outcome details."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import get_args
import unittest

import magnet_provider
import magnet_provider.controller as controller
import magnet_provider.run_outcome as run_outcome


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
                "is_terminal_reconciliation_evidence",
            }
            <= calls
        )
        authoritative_names = {
            carrier.__name__
            for carrier in get_args(run_outcome.AuthoritativeTerminalOutcome)
        }
        authoritative_gates = [
            node
            for node in ast.walk(selected)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Call)
            and isinstance(node.test.func, ast.Attribute)
            and isinstance(node.test.func.value, ast.Name)
            and node.test.func.value.id == outcome_alias
            and node.test.func.attr == "is_authoritative_terminal_outcome"
        ]
        self.assertEqual(len(authoritative_gates), 1)
        gated_nodes = {
            descendant
            for statement in authoritative_gates[0].body
            for descendant in ast.walk(statement)
        }
        authoritative_references = {
            node
            for node in ast.walk(selected)
            if isinstance(node, ast.Attribute)
            and node.attr in authoritative_names
        }
        self.assertTrue(authoritative_references)
        self.assertTrue(authoritative_references <= gated_nodes)

        terminal_reconciliation_names = {
            carrier.__name__
            for carrier in get_args(
                run_outcome.TerminalReconciliationEvidence
            )
        }
        self.assertFalse(
            any(
                isinstance(node, ast.Attribute)
                and node.attr in terminal_reconciliation_names
                for node in ast.walk(selected)
            )
        )

    def test_feed_loop_consumes_only_selected_job_disposition(self) -> None:
        lane_tree = _parse(_PROVIDER_ROOT / "analysis_lane_service.py")
        admission = _function(lane_tree, "_admit_serially")
        controller_aliases = {
            alias.asname or alias.name
            for node in lane_tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "magnet_provider.controller"
        }
        self.assertEqual(len(controller_aliases), 1)
        controller_alias = next(iter(controller_aliases))
        selected_calls = [
            node
            for node in ast.walk(admission)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == controller_alias
            and node.func.attr == "run_selected_job"
        ]
        self.assertEqual(len(selected_calls), 1)
        selected_assignments = [
            node
            for node in ast.walk(admission)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Await)
            and node.value.value is selected_calls[0]
        ]
        self.assertEqual(len(selected_assignments), 1)
        assignment = selected_assignments[0]
        self.assertEqual(len(assignment.targets), 1)
        self.assertIsInstance(assignment.targets[0], ast.Name)
        disposition_name = assignment.targets[0].id

        disposition_matches = [
            node
            for node in ast.walk(admission)
            if isinstance(node, ast.Match)
            and isinstance(node.subject, ast.Name)
            and node.subject.id == disposition_name
        ]
        self.assertEqual(len(disposition_matches), 1)
        disposition_match = disposition_matches[0]
        self.assertEqual(
            sum(
                isinstance(node, ast.Name) and node.id == disposition_name
                for node in ast.walk(admission)
            ),
            2,
        )
        disposition_members = {
            case.pattern.value.attr
            for case in disposition_match.cases
            if isinstance(case.pattern, ast.MatchValue)
            and isinstance(case.pattern.value, ast.Attribute)
            and isinstance(case.pattern.value.value, ast.Attribute)
            and isinstance(case.pattern.value.value.value, ast.Name)
            and case.pattern.value.value.value.id == controller_alias
            and case.pattern.value.value.attr == "SelectedJobDisposition"
        }
        self.assertEqual(
            disposition_members,
            {member.name for member in controller.SelectedJobDisposition},
        )
        self.assertTrue(
            any(
                isinstance(case.pattern, ast.MatchAs)
                and case.pattern.name is None
                for case in disposition_match.cases
            )
        )
        self.assertTrue(
            all(case.guard is None for case in disposition_match.cases)
        )
        self.assertEqual(
            len(disposition_match.cases),
            len(controller.SelectedJobDisposition) + 1,
        )

    def test_outcome_module_does_not_depend_on_lifecycle_owners(self) -> None:
        imported = {
            module
            for module in _imported_modules(_parse(_PROVIDER_ROOT / "run_outcome.py"))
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
