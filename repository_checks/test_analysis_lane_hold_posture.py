from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_hold as lane_hold
import magnet_provider.analysis_lane_service as lane_service
import magnet_provider.controller as controller
import magnet_provider.provider_status as provider_status
import magnet_provider.run_outcome as run_outcome


HOLD = Path(lane_hold.__file__).resolve()
SERVICE = Path(lane_service.__file__).resolve()
CONTROLLER = Path(controller.__file__).resolve()
OUTCOME = Path(run_outcome.__file__).resolve()
STATUS = Path(provider_status.__file__).resolve()
TEST_ROOT = Path(__file__).resolve().parents[1]
HOLD_EVENTS = {
    "FeedCapacityReached",
    "AttemptInProgress",
    "AttemptConflict",
    "ReconciliationRequired",
}
RECONCILIATION_CARRIERS = {
    "StartReconciliationNeeded",
    "AnalysisReconciliationNeeded",
    "CompleteReconciliationNeeded",
    "FailReconciliationNeeded",
    "InvalidStartResponseEvidence",
    "DriftingStartResponseEvidence",
    "InvalidCompleteResponseEvidence",
    "DriftingCompleteResponseEvidence",
    "InvalidFailResponseEvidence",
    "DriftingFailResponseEvidence",
}


class AnalysisLaneHoldPostureTests(unittest.TestCase):
    def test_hold_symbols_have_one_declaration_owner(self) -> None:
        declarations = {
            node.name
            for node in ast.walk(_parse(HOLD))
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        declarations.update(
            node.target.id
            for node in ast.walk(_parse(HOLD))
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
        )
        self.assertEqual(
            declarations
            & {
                "AnalysisLaneHoldOutcome",
                "report_analysis_lane_hold",
                "hold_analysis_lane",
            },
            {
                "AnalysisLaneHoldOutcome",
                "report_analysis_lane_hold",
                "hold_analysis_lane",
            },
        )

    def test_lifecycle_owners_import_hold_without_reimplementing_projection(self) -> None:
        for path in (SERVICE, CONTROLLER):
            tree = _parse(path)
            imports = [
                node
                for node in tree.body
                if isinstance(node, ast.Import)
                and any(
                    alias.name == "magnet_provider.analysis_lane_hold"
                    for alias in node.names
                )
            ]
            with self.subTest(path=path.name):
                self.assertEqual(len(imports), 1)
                self.assertEqual(imports[0].names[0].asname, "_lane_hold")
                declared = {
                    node.name
                    for node in ast.walk(tree)
                    if isinstance(
                        node,
                        (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                    )
                }
                called = {
                    node.func.attr
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                }
                for name in (
                    "_HoldOutcome",
                    "_reconciliation_required_event",
                    "_report_hold",
                    "_hold",
                    "FeedCapacityReached",
                    "AttemptInProgress",
                    "AttemptConflict",
                    "ReconciliationRequired",
                ):
                    self.assertNotIn(name, declared | called)

    def test_hold_module_dependencies_are_narrow(self) -> None:
        imported = {
            alias.name
            for node in ast.walk(_parse(HOLD))
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported.update(
            node.module
            for node in ast.walk(_parse(HOLD))
            if isinstance(node, ast.ImportFrom) and node.module is not None
        )
        self.assertTrue(
            {
                "magnet_provider.analysis_implementation",
                "magnet_provider.job_feed",
                "magnet_provider.provider_event_logging",
                "magnet_provider.provider_events",
                "magnet_provider.provider_status",
                "magnet_provider.run_outcome",
            }
            <= imported
        )
        self.assertFalse(
            imported
            & {
                "magnet_provider.controller",
                "magnet_provider.terminal_delivery",
                "magnet_provider.terminal_intent",
                "magnet_provider.analysis_lane",
                "magnet_provider.analysis_lane_service",
                "magnet_provider.analysis_lane_control",
                "magnet_provider.analysis_runtime",
                "magnet_provider.provider_process",
                "magnet_provider.provider_supervision",
            }
        )

    def test_hold_status_capability_composes_with_the_complete_board(self) -> None:
        tree = _parse(STATUS)
        hold = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "AnalysisLaneHoldStatusBoard"
        )
        self.assertEqual(
            {
                node.name
                for node in hold.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            },
            {"set_hold"},
        )
        complete = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "AnalysisLaneStatusBoard"
        )
        self.assertNotIn(
            "set_hold",
            {
                node.name
                for node in complete.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            },
        )

    def test_event_construction_has_closed_campaign_owners(self) -> None:
        owners = {name: [] for name in HOLD_EVENTS}
        for source in Path(HOLD).parent.glob("*.py"):
            tree = _parse(source)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in owners
                ):
                    owners[node.func.attr].append(source.name)
        self.assertEqual(
            {name: set(values) for name, values in owners.items()},
            {
                **{name: {HOLD.name} for name in HOLD_EVENTS},
                "ReconciliationRequired": {
                    HOLD.name,
                    "provider_attempt_recovery.py",
                },
            },
        )
        source = HOLD.read_text()
        for carrier in RECONCILIATION_CARRIERS:
            self.assertIn(carrier, source)

    def test_fatal_run_error_uses_the_shared_membership_predicate(self) -> None:
        tree = _parse(OUTCOME)
        fatal = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == "FatalRunError"
        )
        self.assertTrue(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "is_reconciliation_evidence"
                for node in ast.walk(fatal)
            )
        )
        self.assertNotIn("StartReconciliationNeeded,", ast.unparse(fatal))

    def test_feed_and_selected_job_holds_have_distinct_callers(self) -> None:
        service = _parse(SERVICE)
        controller_tree = _parse(CONTROLLER)
        self.assertTrue(_calls_attribute(service, "hold_analysis_lane"))
        self.assertTrue(_calls_attribute(controller_tree, "hold_analysis_lane"))
        self.assertTrue(_calls_attribute(controller_tree, "report_analysis_lane_hold"))

        focused = TEST_ROOT / "tests" / "unit" / "test_analysis_lane_hold.py"
        if not focused.is_file():
            focused = TEST_ROOT / "unit" / "test_analysis_lane_hold.py"
        self.assertTrue(focused.is_file())
        self.assertIn("hold_analysis_lane(", focused.read_text())

        for path in (HOLD, SERVICE, CONTROLLER):
            self.assertNotRegex(
                path.read_text(),
                r"projection_dictionary|hold_registry|dynamic_dispatch",
            )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _calls_attribute(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
        for node in ast.walk(tree)
    )


if __name__ == "__main__":
    unittest.main()
