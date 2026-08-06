from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_recovery as lane_recovery
import magnet_provider.analysis_lane_service as lane_service
import magnet_provider.provider_status as provider_status
import magnet_provider.terminal_delivery as lane_delivery


RECOVERY = Path(lane_recovery.__file__).resolve()
SERVICE = Path(lane_service.__file__).resolve()
STATUS = Path(provider_status.__file__).resolve()
CALL = "recover_retained_terminal_intent"
RECOVERY_EVENTS = {
    "TerminalIntentStoreUnavailable",
    "TerminalIntentStoreRecovered",
    "TerminalIntentRecovered",
    "TerminalIntentRetired",
}


class AnalysisLaneRecoveryPostureTests(unittest.TestCase):
    def test_recovery_operation_has_one_declaration_owner(self) -> None:
        owners = [
            source.name
            for source in _production_sources()
            if any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == CALL
                for node in _parse(source).body
            )
        ]
        self.assertEqual(owners, ["analysis_lane_recovery.py"])

    def test_service_imports_and_invokes_recovery_before_activation(self) -> None:
        tree = _parse(SERVICE)
        imports = [
            alias
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "magnet_provider.analysis_lane_recovery"
        ]
        self.assertEqual(len(imports), 1)
        self.assertEqual(imports[0].asname, "_lane_recovery")
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "_lane_recovery"
            and node.func.attr == CALL
        ]
        self.assertEqual(len(calls), 1)
        service_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "AnalysisLaneService"
        )
        run = next(
            node
            for node in service_class.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "run"
        )
        run_calls = {}
        for node in ast.walk(run):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute):
                run_calls[node.func.attr] = node.lineno
            elif isinstance(node.func, ast.Name):
                run_calls[node.func.id] = node.lineno
        self.assertLess(
            run_calls[CALL],
            run_calls["activate"],
        )
        admission_call = next(
            node
            for node in ast.walk(run)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_admit_serially"
        )
        self.assertTrue(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "activate"
                for node in ast.walk(admission_call)
            )
        )
        self.assertTrue(
            any(
                isinstance(node, ast.Return)
                and isinstance(node.value, ast.Name)
                and node.value.id == "recovery_exit"
                for node in ast.walk(run)
            )
        )
        self.assertTrue(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "is_set"
                for node in ast.walk(run)
            )
        )

    def test_recovery_store_ownership_and_event_construction_are_closed(self) -> None:
        owners = []
        for source in _production_sources():
            tree = _parse(source)
            if (
                source.name == "terminal_intent.py"
                or _calls_attribute(tree, "acquire_runtime_ownership")
            ):
                owners.append(source.name)
        self.assertEqual(owners, ["analysis_lane_recovery.py", "terminal_intent.py"])
        for event_name in RECOVERY_EVENTS:
            consumers = [
                source.name
                for source in _production_sources()
                if _constructs_name(_parse(source), event_name)
            ]
            with self.subTest(event=event_name):
                self.assertEqual(consumers, ["analysis_lane_recovery.py"])

    def test_recovery_dependencies_are_narrow(self) -> None:
        imported = _imported_modules(_parse(RECOVERY))
        allowed = {
            "magnet_provider.analysis_implementation",
            "magnet_provider.analysis_lane_hold",
            "magnet_provider.provider_event_logging",
            "magnet_provider.provider_events",
            "magnet_provider.provider_pacing",
            "magnet_provider.provider_policy",
            "magnet_provider.provider_status",
            "magnet_provider.run_outcome",
            "magnet_provider.terminal_delivery",
            "magnet_provider.terminal_intent",
        }
        forbidden = {
            "magnet_provider.analysis_lane",
            "magnet_provider.analysis_lane_control",
            "magnet_provider.analysis_lane_service",
            "magnet_provider.analysis_runtime",
            "magnet_provider.controller",
            "magnet_provider.job_feed",
            "magnet_provider.provider_process",
            "magnet_provider.provider_supervision",
        }
        self.assertEqual(imported, allowed)
        self.assertTrue(imported.isdisjoint(forbidden))

    def test_recovery_has_one_private_cutoff_and_no_manager_surface(self) -> None:
        tree = _parse(RECOVERY)
        self.assertEqual(
            sum(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == CALL
                for node in tree.body
            ),
            1,
        )
        self.assertTrue(
            any(
                isinstance(node, ast.ClassDef)
                and node.name == "_TerminalRecoveryCutoff"
                for node in tree.body
            )
        )
        self.assertNotRegex(
            RECOVERY.read_text(),
            r"class (Recovery|TerminalRecovery)(Manager|Registry)",
        )

    def test_direct_focused_calls_have_only_service_and_unit_owners(self) -> None:
        owners = []
        for source in _maintained_test_sources():
            tree = _parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == CALL
                for node in ast.walk(tree)
            ):
                owners.append(source.name)
        self.assertEqual(owners, ["test_analysis_lane_recovery.py"])

    def test_service_is_the_sole_production_caller(self) -> None:
        owners = []
        for source in _production_sources():
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == CALL
                for node in ast.walk(_parse(source))
            ):
                owners.append(source.name)
        self.assertEqual(owners, ["analysis_lane_service.py"])

    def test_store_results_and_terminal_membership_have_shared_posture(self) -> None:
        tree = _parse(RECOVERY)
        recovery_function = next(
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == CALL
        )
        recovery_source = ast.unparse(recovery_function)
        self.assertIn("claim_result is not None", recovery_source)
        self.assertIn("loaded is not None", recovery_source)
        self.assertIn("type(loaded) is not TerminalIntent", recovery_source)
        self.assertIn("is_terminal_reconciliation_evidence", recovery_source)
        self.assertFalse(
            _contains_closed_membership_literal(
                recovery_function,
                {"CompleteReconciliationNeeded", "FailReconciliationNeeded"},
            )
        )
        for path in (RECOVERY, Path(lane_delivery.__file__).resolve()):
            source = path.read_text()
            self.assertIn("is_authoritative_terminal_outcome", source)
            self.assertNotIn(
                "AttemptCompleteReceipt,\n        AttemptFailReceipt,\n        JobCancelled",
                source,
            )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    return tuple(sorted(RECOVERY.parent.glob("*.py")))


def _maintained_test_sources() -> tuple[Path, ...]:
    project_tests = Path(__file__).resolve().parents[1] / "tests"
    if project_tests.is_dir():
        roots = (project_tests / "unit", project_tests / "integration")
    else:
        roots = (Path("/test-suites/unit"), Path("/test-suites/integration"))
    return tuple(
        sorted(
            path
            for root in roots
            if root.is_dir()
            for path in root.glob("**/*.py")
        )
    )


def _imported_modules(tree: ast.AST) -> set[str]:
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported.update(
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    )
    return {module for module in imported if module.startswith("magnet_provider.")}


def _calls_attribute(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
        for node in ast.walk(tree)
    )


def _constructs_name(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
        for node in ast.walk(tree)
    )


def _contains_closed_membership_literal(tree: ast.AST, members: set[str]) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Tuple, ast.Set)):
            continue
        names = {
            element.id
            if isinstance(element, ast.Name)
            else element.attr
            if isinstance(element, ast.Attribute)
            else ""
            for element in node.elts
        }
        if members <= names:
            return True
    return False
