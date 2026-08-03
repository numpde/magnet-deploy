"""Keep analysis implementations independent of controller lifecycle code."""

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
_CONTRACT_NAMES = frozenset(
    {
        "AnalysisContractError",
        "ClassifiedAnalysisFailure",
        "AnalysisFailed",
        "AnalysisSucceeded",
        "AnalysisIndeterminate",
        "AnalysisUnavailable",
        "ReportedFailurePublication",
        "AnalysisFailureRule",
        "AnalysisFailurePolicy",
        "AnalysisOutcome",
        "RunAuthority",
        "AnalysisRequest",
        "ProviderAnalysisProcessor",
        "require_provider_analysis_processor",
    }
)
_CORE_IMPLEMENTATION_MODULES = (
    "analysis_implementation.py",
    "analysis_runtime.py",
    "analysis_lane.py",
)
_ALLOWED_CONTRACT_DEPENDENCIES = frozenset(
    {
        "magnet_provider.attempt_identity",
        "magnet_provider.attempt_outcome",
        "magnet_provider.attempt_progress",
        "magnet_provider.job_input",
        "magnet_provider.run_generation",
        "magnet_provider.text_provenance",
    }
)


class AnalysisContractPostureTests(unittest.TestCase):
    def test_contract_values_have_one_declaration_owner(self) -> None:
        declarations = {name: [] for name in _CONTRACT_NAMES}
        for source in _production_sources():
            tree = _parse(source)
            for node in tree.body:
                # A typed occurrence may deliberately share the carrier's
                # concise name without redeclaring the analysis contract.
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
                    declarations[name].append(
                        source.name
                        if source.parent in {_PROVIDER_ROOT, _PRODUCT_ROOT}
                        else str(source.relative_to(_REVIEWED_ROOT))
                    )

        self.assertEqual(
            declarations,
            {name: ["analysis_contract.py"] for name in _CONTRACT_NAMES},
        )

    def test_controller_consumes_one_private_contract_module(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "controller.py")
        contract_imports = [
            alias.asname
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "magnet_provider.analysis_contract"
        ]
        self.assertEqual(contract_imports, ["_analysis"])
        self.assertFalse(
            any(
                isinstance(node, ast.ImportFrom)
                and node.module == "magnet_provider.analysis_contract"
                for node in tree.body
            )
        )
        for name in _CONTRACT_NAMES:
            with self.subTest(name=name):
                self.assertFalse(hasattr(controller, name))

    def test_implementation_modules_do_not_import_controller(self) -> None:
        sources = [
            *(_PROVIDER_ROOT / name for name in _CORE_IMPLEMENTATION_MODULES),
            *(
                source
                for source in (_REVIEWED_ROOT / "models").glob(
                    "*/provider/magnet_provider_bindings/**/*.py"
                )
            ),
        ]
        for source in sources:
            with self.subTest(source=str(source)):
                self.assertNotIn(
                    "magnet_provider.controller",
                    _imported_modules(_parse(source)),
                )

    def test_tests_do_not_import_contract_values_from_controller(self) -> None:
        for source in Path("/test-suites").glob("**/*.py"):
            tree = _parse(source)
            imported = {
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module == "magnet_provider.controller"
                for alias in node.names
            }
            with self.subTest(source=str(source)):
                self.assertEqual(imported & _CONTRACT_NAMES, set())

    def test_production_does_not_import_contract_values_from_controller(
        self,
    ) -> None:
        for source in _production_sources():
            tree = _parse(source)
            imported = {
                alias.name
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom)
                and node.module == "magnet_provider.controller"
                for alias in node.names
            }
            with self.subTest(source=str(source)):
                self.assertEqual(imported & _CONTRACT_NAMES, set())

    def test_contract_has_only_dependency_light_provider_imports(self) -> None:
        source = _PROVIDER_ROOT / "analysis_contract.py"
        imported = {
            module
            for module in _imported_modules(_parse(source))
            if module.startswith("magnet_provider.")
        }

        self.assertEqual(imported, _ALLOWED_CONTRACT_DEPENDENCIES)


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
