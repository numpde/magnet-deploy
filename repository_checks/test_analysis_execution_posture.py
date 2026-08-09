"""Keep processor execution and retry below the selected-Job controller seam."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_ROOT = Path(magnet_provider.__file__).resolve().parent
_PUBLIC = {
    "AnalysisAvailability",
    "AnalysisRetryWait",
    "AnalysisExecutionOutcome",
    "AnalysisExecutionFailureReason",
    "AnalysisExecutionError",
    "execute_analysis_until_available",
}
_MOVED = {
    "_AttemptProgressState",
    "_BoundAttemptProgressReporter",
    "_ProgressReportingError",
    "_AnalysisRetryLoopExit",
    "_AnalysisAvailability",
    "_AnalysisRetryWait",
    "_InvalidProcessorAnalysisOutcome",
    "_process_until_available",
    "_process_while_job_is_active",
}


class AnalysisExecutionPostureTests(unittest.TestCase):
    def test_public_execution_surface_has_one_owner(self) -> None:
        declarations = {name: [] for name in _PUBLIC}
        for path in (_ROOT / "analysis_execution.py", _ROOT / "controller.py"):
            tree = _parse(path)
            for node in tree.body:
                name = _declared_name(node)
                if name in declarations:
                    declarations[name].append(path.name)
        self.assertEqual(
            declarations,
            {name: ["analysis_execution.py"] for name in _PUBLIC},
        )

    def test_controller_uses_one_private_execution_module(self) -> None:
        tree = _parse(_ROOT / "controller.py")
        imports = {
            alias.name: alias.asname
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertEqual(
            imports.get("magnet_provider.analysis_execution"),
            "_analysis_execution",
        )
        self.assertEqual(
            sum(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "_analysis_execution"
                and node.func.attr == "execute_analysis_until_available"
                for node in ast.walk(tree)
            ),
            1,
        )

    def test_controller_declares_no_execution_helpers(self) -> None:
        declared = {
            name
            for node in ast.walk(_parse(_ROOT / "controller.py"))
            if (name := _declared_name(node)) is not None
        }
        self.assertTrue(_MOVED.isdisjoint(declared))

    def test_execution_dependencies_are_narrow(self) -> None:
        tree = _parse(_ROOT / "analysis_execution.py")
        imported = {
            alias.name
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imported |= {
            node.module
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module
        }
        imported = {name for name in imported if name.startswith("magnet_provider.")}
        self.assertEqual(
            imported,
            {
                "magnet_provider.analysis_contract",
                "magnet_provider.attempt_progress",
                "magnet_provider.provider_event_logging",
                "magnet_provider.provider_events",
                "magnet_provider.provider_protocol",
            },
        )

    def test_execution_owns_processor_and_progress_calls(self) -> None:
        for name in (
            "process",
            "report_attempt_progress",
            "parse_attempt_progress_response",
            "prepare_attempt_progress",
        ):
            consumers = []
            for path in (_ROOT / "analysis_execution.py", _ROOT / "controller.py"):
                if _calls_name(_parse(path), name):
                    consumers.append(path.name)
            with self.subTest(name=name):
                self.assertEqual(consumers, ["analysis_execution.py"])

    def test_no_detached_task_or_policy_load(self) -> None:
        tree = _parse(_ROOT / "analysis_execution.py")
        self.assertFalse(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "asyncio"
                and node.func.attr == "create_task"
                for node in ast.walk(tree)
            )
        )
        self.assertFalse(_calls_name(tree, "load"))

    def test_execution_contract_and_progress_ownership_are_exact(self) -> None:
        execution = (_ROOT / "analysis_execution.py").read_text(encoding="utf-8")
        controller = (_ROOT / "controller.py").read_text(encoding="utf-8")
        self.assertEqual(
            execution.count("ProgressUnconfirmed("),
            1,
        )
        for advisory_type in (
            "ExecutionAttemptUnavailable",
            "ExecutionAttemptNotFound",
            "ExecutionAttemptConflict",
        ):
            self.assertIn(
                f"type(delivery) is _provider_protocol.{advisory_type}",
                execution,
            )
        protocol_failure = execution.index(
            "type(delivery) is _provider_protocol.ProviderProtocolFailure"
        )
        unconfirmed = execution.index("_events.ProgressUnconfirmed(")
        self.assertLess(protocol_failure, unconfirmed)
        self.assertIn(
            "raise _ProgressReportingError",
            execution[protocol_failure:unconfirmed],
        )
        reporter_start = execution.index("class _BoundAttemptProgressReporter")
        reporter_end = execution.index("async def execute_analysis_until_available")
        reporter = execution[reporter_start:reporter_end]
        self.assertNotIn("implementation_ref", reporter)
        self.assertNotIn("analysis_kind_ref", reporter)
        self.assertIn("_ANALYSIS_EXECUTION_FAILURE_PROJECTION", controller)
        self.assertNotIn("else:\n            reason =", controller)
        self.assertIn("set(_ANALYSIS_EXECUTION_FAILURE_PROJECTION)", controller)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _declared_name(node: ast.AST) -> str | None:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name):
            return target.id
    return None


def _calls_name(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == name)
            or (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        )
        for node in ast.walk(tree)
    )
