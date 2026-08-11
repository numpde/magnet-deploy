"""Keep continual provider Attempt reconciliation singular and process-owned."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_ROOT = Path(magnet_provider.__file__).resolve().parent
_RECONCILIATION = _ROOT / "provider_attempt_recovery.py"
_PUBLIC_OPERATION = "reconcile_provider_attempts"
_OWNERSHIP = "ProviderAttemptOwnership"


class ProviderAttemptRecoveryPostureTests(unittest.TestCase):
    def test_reconciliation_and_live_ownership_have_one_owner(self) -> None:
        declarations = {_PUBLIC_OPERATION: [], _OWNERSHIP: []}
        for source in _production_sources():
            for node in _parse(source).body:
                if (
                    isinstance(node, ast.AsyncFunctionDef)
                    and node.name == _PUBLIC_OPERATION
                ):
                    declarations[_PUBLIC_OPERATION].append(source.name)
                if isinstance(node, ast.ClassDef) and node.name == _OWNERSHIP:
                    declarations[_OWNERSHIP].append(source.name)

        self.assertEqual(
            declarations,
            {
                _PUBLIC_OPERATION: ["provider_attempt_recovery.py"],
                _OWNERSHIP: ["provider_attempt_recovery.py"],
            },
        )

    def test_reconciler_has_no_terminal_or_lane_lifecycle_dependencies(self) -> None:
        imported = _imported_modules(_parse(_RECONCILIATION))
        self.assertFalse(
            {
                "magnet_provider.analysis_lane_control",
                "magnet_provider.analysis_lane_hold",
                "magnet_provider.analysis_lane_service",
                "magnet_provider.controller",
                "magnet_provider.terminal_delivery",
            }
            & imported
        )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> set[str]:
    modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            modules.add(node.module)
    return modules


def _production_sources() -> tuple[Path, ...]:
    return tuple(sorted(_ROOT.glob("*.py")))


if __name__ == "__main__":
    unittest.main()
