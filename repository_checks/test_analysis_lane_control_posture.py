"""Keep selected-Job callbacks independent of lifecycle orchestration."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.analysis_lane_control as lane_control


_CONTROL = Path(lane_control.__file__).resolve()
_ALLOWED_PROVIDER_DEPENDENCIES = {
    "magnet_provider.analysis_implementation",
    "magnet_provider.provider_event_logging",
    "magnet_provider.provider_events",
    "magnet_provider.provider_pacing",
    "magnet_provider.provider_policy",
    "magnet_provider.provider_status",
}


class AnalysisLaneControlPostureTests(unittest.TestCase):
    def test_control_is_dependency_light_and_lifecycle_free(self) -> None:
        tree = ast.parse(
            _CONTROL.read_text(encoding="utf-8"),
            filename=str(_CONTROL),
        )
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        }

        self.assertEqual(
            {
                dependency
                for dependency in imported
                if dependency.startswith("magnet_provider.")
            },
            _ALLOWED_PROVIDER_DEPENDENCIES,
        )


if __name__ == "__main__":
    unittest.main()
