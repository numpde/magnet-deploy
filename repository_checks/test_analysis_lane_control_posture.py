from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_control as lane_control
import magnet_provider.analysis_lane_service as lane_service
import magnet_provider.controller as controller
import magnet_provider.provider_status as provider_status


CONTROL = Path(lane_control.__file__).resolve()
SERVICE = Path(lane_service.__file__).resolve()
CONTROLLER = Path(controller.__file__).resolve()
STATUS = Path(provider_status.__file__).resolve()
TEST_ROOT = Path(__file__).resolve().parents[1]
CALLBACKS = {
    "report_attempt_observation_availability",
    "report_analysis_availability",
    "wait_before_analysis_retry",
    "wait_before_start_redelivery",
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

    def test_selected_job_owner_imports_control_and_lane_service_does_not(self) -> None:
        controller_tree = ast.parse(CONTROLLER.read_text())
        imports = [
            node
            for node in controller_tree.body
            if isinstance(node, ast.Import)
            and any(
                alias.name == "magnet_provider.analysis_lane_control"
                for alias in node.names
            )
        ]
        self.assertEqual(len(imports), 1)
        self.assertEqual(imports[0].names[0].asname, "_lane_control")

        service_tree = ast.parse(SERVICE.read_text())
        self.assertFalse(
            any(
                isinstance(node, ast.Import)
                and any(
                    alias.name == "magnet_provider.analysis_lane_control"
                    for alias in node.names
                )
                for node in service_tree.body
            )
        )
        declared = {
            node.name
            for node in ast.walk(service_tree)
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
        self.assertEqual(
            methods,
            CALLBACKS | {"terminal_retry_error", "operation_control_error"},
        )

    def test_control_status_port_is_narrow_and_complete_board_inherits_it(self) -> None:
        status_tree = ast.parse(STATUS.read_text())
        control = next(
            node
            for node in status_tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "AnalysisLaneControlStatusBoard"
        )
        control_methods = {
            node.name
            for node in control.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertEqual(
            control_methods,
            {
                "set_attempt_observation_available",
                "set_analysis_available",
            },
        )
        complete = next(
            node
            for node in status_tree.body
            if isinstance(node, ast.ClassDef) and node.name == "AnalysisLaneStatusBoard"
        )
        self.assertEqual(
            {
                base.id
                for base in complete.bases
                if isinstance(base, ast.Name)
            },
            {
                "AnalysisLaneControlStatusBoard",
                "AnalysisLaneRecoveryStatusBoard",
                "Protocol",
            },
        )
        self.assertFalse(
            {
                "set_attempt_observation_available",
                "set_analysis_available",
            }
            & {
                node.name
                for node in complete.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        )
        validator = next(
            node
            for node in status_tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "require_analysis_lane_status_board"
        )
        self.assertTrue(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "require_analysis_lane_control_status_board"
                for node in ast.walk(validator)
            )
        )

    def test_control_uses_only_the_narrow_status_port(self) -> None:
        source = CONTROL.read_text()
        self.assertIn("AnalysisLaneControlStatusBoard", source)
        self.assertIn("require_analysis_lane_control_status_board", source)
        for name in (
            "AnalysisLaneStatusBoard",
            "require_analysis_lane_status_board",
            "stop_event",
            "set_processor_ready",
            "set_feed_available",
            "revalidate_processor_after_terminal",
            "set_hold",
            "publish_fatal",
        ):
            self.assertNotIn(name, source)

    def test_operational_owner_and_focused_tests_have_exact_posture(self) -> None:
        tree = ast.parse(CONTROL.read_text())
        selected = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "SelectedJobControl"
        )
        self.assertTrue(
            any(
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Name)
                and decorator.func.id == "dataclass"
                and {
                    keyword.arg: ast.literal_eval(keyword.value)
                    for keyword in decorator.keywords
                    if keyword.arg in {"slots", "eq", "kw_only"}
                }
                == {"slots": True, "eq": False, "kw_only": True}
                for decorator in selected.decorator_list
            )
        )
        focused = TEST_ROOT / "tests" / "unit" / "test_analysis_lane_control.py"
        if not focused.is_file():
            focused = TEST_ROOT / "unit" / "test_analysis_lane_control.py"
        focused_source = focused.read_text()
        self.assertNotIn("AnalysisLaneStatusBoard", focused_source)
        self.assertNotIn("control._", focused_source)
        self.assertNotIn("is control.policy", focused_source)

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

    def test_direct_construction_is_owned_by_selected_job_lifecycle(self) -> None:
        candidates = (
            CONTROLLER,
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
            {"controller.py", "test_analysis_lane_control.py"},
        )
        for path in (CONTROL, CONTROLLER, SERVICE):
            source = path.read_text()
            self.assertNotRegex(
                source,
                r"callback_registry|callback_mapping|dynamic_dispatch",
            )


if __name__ == "__main__":
    unittest.main()
