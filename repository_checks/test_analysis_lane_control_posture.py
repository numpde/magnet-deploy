from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_control as lane_control
import magnet_provider.analysis_lane_service as lane_service


CONTROL = Path(lane_control.__file__).resolve()
SERVICE = Path(lane_service.__file__).resolve()
ROOT = CONTROL.parent.parent
TEST_ROOT = Path(__file__).resolve().parents[1]
CALLBACKS = {
    "report_attempt_observation_availability",
    "report_analysis_availability",
    "wait_before_analysis_retry",
    "wait_before_attempt_observation",
    "wait_before_terminal_retention_retry",
    "wait_before_terminal_retirement_retry",
    "wait_before_terminal_redelivery",
}


class AnalysisLaneControlPostureTests(unittest.TestCase):
    def test_control_symbols_have_one_declaration_owner(self) -> None:
        tree = ast.parse(CONTROL.read_text())
        declarations = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertEqual(
            declarations & {"SelectedJobControl", "TerminalRetryCutoff"},
            {"SelectedJobControl", "TerminalRetryCutoff"},
        )
        old_control = "_SelectedJob" + "Control"
        old_cutoff = "_TerminalRetry" + "Cutoff"
        for path in ROOT.rglob("*.py"):
            self.assertNotIn(old_control, path.read_text())
            self.assertNotIn(old_cutoff, path.read_text())

    def test_service_imports_one_private_control_module_without_callbacks(self) -> None:
        tree = ast.parse(SERVICE.read_text())
        imports = [
            node
            for node in tree.body
            if isinstance(node, ast.Import)
            and any(alias.name == "magnet_provider.analysis_lane_control" for alias in node.names)
        ]
        self.assertEqual(len(imports), 1)
        self.assertEqual(imports[0].names[0].asname, "_lane_control")
        declared = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertFalse(declared & CALLBACKS)

    def test_control_declares_exact_public_callback_surface(self) -> None:
        tree = ast.parse(CONTROL.read_text())
        selected = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "SelectedJobControl"
        )
        methods = {
            node.name
            for node in selected.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith("_")
        }
        self.assertEqual(methods, CALLBACKS | {"terminal_retry_error", "operation_control_error"})

    def test_dependencies_are_light_and_lifecycle_free(self) -> None:
        tree = ast.parse(CONTROL.read_text())
        imported = {
            *(
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
            ),
            *(
                node.module
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module is not None
            ),
        }
        for required in (
            "magnet_provider.analysis_implementation",
            "magnet_provider.provider_event_logging",
            "magnet_provider.provider_events",
            "magnet_provider.provider_pacing",
            "magnet_provider.provider_policy",
            "magnet_provider.provider_status",
            "magnet_provider.terminal_intent",
        ):
            self.assertIn(required, imported)
        forbidden = {
            "magnet_provider.controller",
            "magnet_provider.run_outcome",
            "magnet_provider.job_feed",
            "magnet_provider.terminal_delivery",
            "magnet_provider.analysis_lane",
            "magnet_provider.analysis_lane_service",
            "magnet_provider.analysis_runtime",
            "magnet_provider.provider_process",
            "magnet_provider.provider_supervision",
        }
        self.assertFalse(imported & forbidden)

    def test_direct_construction_and_no_dispatch_machinery(self) -> None:
        candidates = (
            SERVICE,
            TEST_ROOT / "tests" / "unit" / "test_analysis_lane_control.py",
            TEST_ROOT / "unit" / "test_analysis_lane_control.py",
        )
        occurrences = [
            path
            for path in candidates
            if path.is_file() and "SelectedJobControl(" in path.read_text()
        ]
        self.assertEqual(
            {path.name for path in occurrences},
            {"analysis_lane_service.py", "test_analysis_lane_control.py"},
        )
        for path in (CONTROL, SERVICE):
            source = path.read_text()
            self.assertNotRegex(
                source,
                r"callback_registry|callback_mapping|dynamic_dispatch|forwarding_wrapper",
            )
