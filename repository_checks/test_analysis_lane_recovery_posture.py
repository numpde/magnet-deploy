from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_recovery as lane_recovery
import magnet_provider.analysis_lane_service as lane_service
import magnet_provider.provider_status as provider_status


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
        recovery_line = calls[0].lineno
        activation_lines = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "activate"
        ]
        self.assertTrue(activation_lines)
        self.assertLess(recovery_line, min(activation_lines))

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
            "magnet_provider.attempt_outcome",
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
        classes = [
            node.name
            for node in tree.body
            if isinstance(node, ast.ClassDef)
        ]
        self.assertEqual(classes, ["_TerminalRecoveryCutoff"])
        declarations = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        self.assertEqual(declarations, {CALL, "_terminal_recovery_failed", "_TerminalRecoveryCutoff"})

    def test_direct_focused_calls_have_only_service_and_unit_owners(self) -> None:
        owners = []
        focused_test = Path(__file__).resolve().parents[1] / "tests" / "unit" / "test_analysis_lane_recovery.py"
        if not focused_test.is_file():
            focused_test = Path(__file__).resolve().parents[1] / "unit" / "test_analysis_lane_recovery.py"
        sources = (SERVICE, focused_test)
        for source in sources:
            tree = _parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == CALL
                for node in ast.walk(tree)
            ):
                owners.append(source.name)
        self.assertEqual(owners, ["analysis_lane_service.py", "test_analysis_lane_recovery.py"])


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    return tuple(sorted(RECOVERY.parent.glob("*.py")))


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
