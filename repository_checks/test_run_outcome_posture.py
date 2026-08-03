"""Keep lane orchestration independent of controller result declarations."""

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
                name = _declaration_name(node)
                if name in declarations:
                    declarations[name].append(source.name)
        self.assertEqual(
            declarations,
            {name: ["run_outcome.py"] for name in _OUTCOME_NAMES},
        )

    def test_consumers_import_one_private_outcome_module(self) -> None:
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

    def test_lane_service_uses_only_controller_operations(self) -> None:
        source = _PROVIDER_ROOT / "analysis_lane_service.py"
        tree = _parse(source)
        controller_attributes = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_controller"
        }
        self.assertEqual(
            controller_attributes,
            {"run_one", "deliver_retained_terminal_intent"},
        )
        imports = _imported_modules(tree)
        self.assertNotIn("magnet_provider.provider_http", imports)
        self.assertNotIn("FileTerminalIntentStore", source.read_text(encoding="utf-8"))
        self.assertNotIn("ProviderHttpClient", source.read_text(encoding="utf-8"))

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

    def test_lane_ports_and_concrete_composition_have_one_owner_each(self) -> None:
        lane_tree = _parse(_PROVIDER_ROOT / "analysis_lane_service.py")
        lane_declarations = {
            _declaration_name(node) for node in lane_tree.body
        }
        self.assertTrue(
            {
                "AnalysisLaneProviderClient",
                "require_analysis_lane_provider_client",
                "AnalysisLaneTerminalIntentStore",
                "require_analysis_lane_terminal_intent_store",
            }
            <= lane_declarations
        )
        process_text = (_PROVIDER_ROOT / "provider_process.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("ProviderHttpClient(", process_text)
        self.assertIn("FileTerminalIntentStore(", process_text)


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
