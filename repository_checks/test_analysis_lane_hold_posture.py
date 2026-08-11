"""Keep hold projection below lifecycle orchestration."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_hold as lane_hold


_HOLD = Path(lane_hold.__file__).resolve()
_ALLOWED_PROVIDER_DEPENDENCIES = {
    "magnet_provider.analysis_implementation",
    "magnet_provider.job_feed",
    "magnet_provider.provider_event_logging",
    "magnet_provider.provider_events",
    "magnet_provider.provider_status",
    "magnet_provider.run_outcome",
}


class AnalysisLaneHoldPostureTests(unittest.TestCase):
    def test_hold_projection_is_dependency_light(self) -> None:
        tree = ast.parse(_HOLD.read_text(encoding="utf-8"), filename=str(_HOLD))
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
