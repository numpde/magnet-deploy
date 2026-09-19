"""Keep continual Attempt reconciliation below selected-Job lifecycle owners."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_RECONCILIATION = (
    Path(magnet_provider.__file__).resolve().parent
    / "provider_attempt_recovery.py"
)
_FORBIDDEN_LIFECYCLE_DEPENDENCIES = {
    "magnet_provider.analysis_lane_control",
    "magnet_provider.analysis_lane_hold",
    "magnet_provider.analysis_lane_service",
    "magnet_provider.controller",
}


class ProviderAttemptRecoveryPostureTests(unittest.TestCase):
    def test_reconciler_does_not_depend_on_selected_job_lifecycle(self) -> None:
        for path in (_RECONCILIATION, _RECONCILIATION.with_name("terminal_delivery.py")):
            with self.subTest(owner=path.name):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                imported = {
                    alias.name
                    for node in tree.body
                    if isinstance(node, ast.Import)
                    for alias in node.names
                } | {
                    node.module
                    for node in tree.body
                    if isinstance(node, ast.ImportFrom) and node.module is not None
                }
                self.assertTrue(_FORBIDDEN_LIFECYCLE_DEPENDENCIES.isdisjoint(imported))



if __name__ == "__main__":
    unittest.main()
