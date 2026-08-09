"""Keep feed orchestration independent of selected-Job outcome details."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
import magnet_provider.controller as controller
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_OUTCOME_NAMES = frozenset(
    {
        "RunOutcomeError",
        "ExistingInProgress",
        "ExistingTerminal",
        "SelectionNotAdmitted",
        "StaleSelection",
        "InputReadUnavailable",
        "AnalysisProcessorUnavailable",
        "AttemptObservationGapExpired",
        "JobCancelled",
        "StartConflict",
        "StartNotDelivered",
        "StartReconciliationNeeded",
        "TerminalReconciliationReason",
        "CompleteReconciliationNeeded",
        "FailReconciliationNeeded",
        "AnalysisReconciliationReason",
        "AnalysisReconciliationNeeded",
        "InvalidStartResponseEvidence",
        "DriftingStartResponseEvidence",
        "InvalidCompleteResponseEvidence",
        "DriftingCompleteResponseEvidence",
        "InvalidFailResponseEvidence",
        "DriftingFailResponseEvidence",
        "ReconciliationEvidence",
        "TerminalIntentOutcome",
        "RunOneOutcome",
        "FatalRunError",
    }
)
_ALLOWED_OUTCOME_DEPENDENCIES = frozenset(
    {
        "magnet_provider.attempt_identity",
        "magnet_provider.attempt_outcome",
        "magnet_provider.attempt_start",
        "magnet_provider.protocol_values",
        "magnet_provider.provider_protocol",
    }
)


class RunOutcomePostureTests(unittest.TestCase):
    def test_run_outcomes_have_one_declaration_owner(self) -> None:
        declarations = {name: [] for name in _OUTCOME_NAMES}
        for source in _production_sources():
            for node in _parse(source).body:
                if (
                    source.name == "provider_events.py"
                    and isinstance(node, ast.ClassDef)
                    and any(
                        isinstance(base, ast.Name) and base.id == "ProviderEvent"
                        for base in node.bases
                    )
                ):
                    continue
                name = _declaration_name(node)
                if name in declarations:
                    declarations[name].append(source.name)
        self.assertEqual(
            declarations,
            {name: ["run_outcome.py"] for name in _OUTCOME_NAMES},
        )

    def test_selected_job_owner_and_lane_import_outcomes_privately(self) -> None:
        for module_name in ("controller.py", "analysis_lane_service.py"):
            with self.subTest(module_name=module_name):
                tree = _parse(_PROVIDER_ROOT / module_name)
                imports = [
                    alias.asname
                    for node in tree.body
                    if isinstance(node, ast.Import)
                    for alias in node.names
                    if alias.name == "magnet_provider.run_outcome"
                ]
                self.assertEqual(imports, ["_run_outcome"])
                self.assertFalse(
                    any(
                        isinstance(node, ast.ImportFrom)
                        and node.module == "magnet_provider.run_outcome"
                        for node in tree.body
                    )
                )
        for name in _OUTCOME_NAMES:
            with self.subTest(name=name):
                self.assertFalse(hasattr(controller, name))

    def test_feed_loop_consumes_only_selected_job_disposition(self) -> None:
        lane_tree = _parse(_PROVIDER_ROOT / "analysis_lane_service.py")
        admission = _function(lane_tree, "_admit_serially")
        selected_call = next(
            node
            for node in ast.walk(admission)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_run_selected_job"
        )
        self.assertTrue(
            any(
                keyword.arg == "as_disposition"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in selected_call.keywords
            )
        )
        controller_attributes = {
            node.attr
            for node in ast.walk(admission)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_controller"
        }
        self.assertEqual(controller_attributes, {"SelectedJobDisposition"})

        compatibility = _function(lane_tree, "_run_selected_job")
        compatibility_attributes = {
            node.attr
            for node in ast.walk(compatibility)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_controller"
        }
        self.assertEqual(
            compatibility_attributes,
            {"SelectedJobDisposition", "run_selected_job", "_run_selected_job"},
        )

        imports = _imported_modules(lane_tree)
        self.assertNotIn("magnet_provider.analysis_lane_control", imports)
        self.assertNotIn("magnet_provider.terminal_delivery", imports)
        source = (_PROVIDER_ROOT / "analysis_lane_service.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("SelectedJobControl(", source)
        self.assertNotIn("is_authoritative_terminal_outcome", source)
        self.assertNotIn("is_terminal_reconciliation_evidence", source)

    def test_selected_job_owner_composes_control_and_attempt_transition(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "controller.py")
        selected = _function(tree, "_run_selected_job")
        controller_attributes = {
            node.attr
            for node in ast.walk(selected)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_lane_control"
        }
        self.assertIn("SelectedJobControl", controller_attributes)
        self.assertTrue(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "run_one"
                for node in ast.walk(selected)
            )
        )

    def test_code_does_not_import_outcomes_from_controller(self) -> None:
        sources = (*_production_sources(), *Path("/test-suites").glob("**/*.py"))
        for source in sources:
            imported = {
                alias.name
                for node in ast.walk(_parse(source))
                if isinstance(node, ast.ImportFrom)
                and node.module == "magnet_provider.controller"
                for alias in node.names
            }
            with self.subTest(source=str(source)):
                self.assertEqual(imported & _OUTCOME_NAMES, set())

    def test_outcome_module_has_only_dependency_light_imports(self) -> None:
        imported = {
            module
            for module in _imported_modules(_parse(_PROVIDER_ROOT / "run_outcome.py"))
            if module.startswith("magnet_provider.")
        }
        self.assertEqual(imported, _ALLOWED_OUTCOME_DEPENDENCIES)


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


def _production_sources() -> tuple[Path, ...]:
    return (
        *_PROVIDER_ROOT.glob("*.py"),
        *(_REVIEWED_ROOT / "models").glob("**/*.py"),
        *_PRODUCT_ROOT.glob("*.py"),
    )


def _declaration_name(node: ast.stmt) -> str | None:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name):
            return target.id
    return None


def _imported_modules(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported
