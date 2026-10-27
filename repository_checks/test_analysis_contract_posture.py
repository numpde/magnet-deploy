"""Keep analysis implementations independent of controller lifecycle code."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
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
        "provider_core.job_input",
        "provider_core.analysis",
        "magnet_provider.run_generation",
        "magnet_provider.text_provenance",
    }
)


class AnalysisContractPostureTests(unittest.TestCase):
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

    def test_contract_has_only_dependency_light_provider_imports(self) -> None:
        source = _PROVIDER_ROOT / "analysis_contract.py"
        imported = {
            module
            for module in _imported_modules(_parse(source))
            if module.startswith(("magnet_provider.", "provider_core."))
        }

        self.assertEqual(imported, _ALLOWED_CONTRACT_DEPENDENCIES)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported
