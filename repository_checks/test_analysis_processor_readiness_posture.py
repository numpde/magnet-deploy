"""Keep paced readiness free of Server A mutation authority."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_READINESS = (
    Path(magnet_provider.__file__).resolve().parent
    / "analysis_processor_readiness.py"
)
_ALLOWED_PROVIDER_DEPENDENCIES = {
    "magnet_provider.analysis_lane",
    "magnet_provider.provider_event_logging",
    "magnet_provider.provider_events",
    "magnet_provider.provider_pacing",
    "magnet_provider.provider_status",
    "magnet_provider.run_outcome",
    "magnet_provider.runner_session",
}


class AnalysisProcessorReadinessPostureTests(unittest.TestCase):
    def test_readiness_has_no_server_a_mutation_capability(self) -> None:
        tree = ast.parse(
            _READINESS.read_text(encoding="utf-8"),
            filename=str(_READINESS),
        )
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name.startswith("magnet_provider.")
        } | {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            and node.module is not None
            and node.module.startswith("magnet_provider.")
        }
        self.assertEqual(imported, _ALLOWED_PROVIDER_DEPENDENCIES)


if __name__ == "__main__":
    unittest.main()
