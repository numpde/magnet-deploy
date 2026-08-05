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
        allowed = {
            "execute_analysis_until_available": {"test_analysis_execution.py"},
            "begin_attempt_observation": {"test_attempt_observation.py"},
            "resolve_completion_conflict_as_job_cancellation": {
                "test_attempt_observation.py",
            },
            "retain_and_deliver_terminal_command": {"test_terminal_delivery.py"},
            "deliver_retained_terminal_intent": {"test_terminal_delivery.py"},
        }
        found: dict[str, set[str]] = {name: set() for name in allowed}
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
        for name, owners in allowed.items():
            self.assertEqual(found[name], owners, (name, found[name]))

    def test_run_one_classes_and_module_helper_are_real(self) -> None:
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
        expected = {
            "RunOneAdmissionTests": {
                "test_out_of_scope_selection_is_rejected_before_effects",
                "test_processor_kind_is_checked_before_provider_io",
                "test_processor_readiness_gates_attempt_admission",
                "test_missing_provider_job_closes_as_stale_at_input_read",
                "test_input_read_unavailability_returns_retryable_marker",
                "test_replayed_start_never_opens_analysis",
                "test_start_response_errors_retain_only_safe_reconciliation",
            },
            "RunOneCoordinationTests": {
                "test_cancellation_stops_and_joins_analysis_without_terminal",
                "test_controller_cancellation_joins_analysis_and_observer",
                "test_cancellation_before_analysis_never_enters_processor",
                "test_attempt_observation_failure_holds_the_started_attempt",
                "test_unavailable_analysis_retries_inside_one_started_attempt",
                "test_retry_cancellation_survives_cancelled_event_destination",
                "test_unavailability_cannot_escape_the_retry_boundary",
                "test_complete_conflict_resolves_late_job_cancellation",
            },
            "RunOneAuthorizationTests": {
                "test_indeterminate_analysis_holds_without_terminal_submission",
                "test_unauthorized_success_stops_before_terminal_submission",
                "test_fresh_attempt_submits_one_exact_authorized_success",
                "test_fresh_attempt_forwards_policy_authorized_message",
                "test_local_failure_policy_holds_without_terminal_submission",
                "test_unknown_failure_kind_stops_without_terminal_submission",
                "test_forwarding_rule_without_reported_message_holds_attempt",
            },
            "RunOneBoundaryTests": {
                "test_input_read_exception_is_a_data_free_fatal_fault",
                "test_invalid_input_read_outcomes_detach_controller_traceback",
                "test_start_exception_retains_only_reconciliation",
                "test_processor_exception_retains_only_reconciliation",
                "test_wrong_analysis_carrier_stops_before_terminal_delivery",
                "test_terminal_delivery_exceptions_retain_exact_intent",
            },
        }
        self.assertEqual(set(classes), set(expected))
        self.assertNotIn("RunOneLifecycleTests", classes)
        for name, anchors in expected.items():
            node = classes[name]
            self.assertFalse(ast.get_docstring(node).startswith("Reserved"))
            methods = {
                item.name
                for item in node.body
                if isinstance(item, (ast.AsyncFunctionDef, ast.FunctionDef))
                and item.name.startswith("test_")
            }
            self.assertTrue(methods)
            self.assertTrue(anchors <= methods, (name, anchors - methods))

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
