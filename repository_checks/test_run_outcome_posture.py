"""Keep feed orchestration independent of selected-Job outcome details."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent


class RunOutcomePostureTests(unittest.TestCase):

    def test_outcome_module_does_not_depend_on_lifecycle_owners(self) -> None:
        imported = {
            module
            for module in _imported_modules(
                _parse(_PROVIDER_ROOT / "run_outcome.py")
            )
            if module.startswith("magnet_provider.")
        }
        self.assertFalse(
            imported
            & {
                "magnet_provider.analysis_lane_control",
                "magnet_provider.analysis_execution",
                "magnet_provider.analysis_lane",
                "magnet_provider.analysis_lane_hold",
                "magnet_provider.analysis_lane_service",
                "magnet_provider.analysis_processor_readiness",
                "magnet_provider.analysis_runtime",
                "magnet_provider.attempt_observation",
                "magnet_provider.controller",
                "magnet_provider.job_feed",
                "magnet_provider.attempt_ownership",
                "magnet_provider.provider_process",
                "magnet_provider.provider_supervision",
                "magnet_provider.terminal_handoff",
            }
        )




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
