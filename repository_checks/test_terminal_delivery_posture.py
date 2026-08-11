"""Keep terminal delivery independent of process lifecycle owners."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_DELIVERY = _PROVIDER_ROOT / "terminal_delivery.py"


class TerminalDeliveryPostureTests(unittest.TestCase):
    def test_delivery_does_not_depend_on_process_lifecycle_owners(self) -> None:
        imported = {
            node.module
            for node in ast.walk(_parse(_DELIVERY))
            if isinstance(node, ast.ImportFrom)
            and node.module is not None
            and node.module.startswith("magnet_provider.")
        } | {
            alias.name
            for node in ast.walk(_parse(_DELIVERY))
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name.startswith("magnet_provider.")
        }
        self.assertFalse(
            imported
            & {
                "magnet_provider.analysis_lane_control",
                "magnet_provider.analysis_lane_service",
                "magnet_provider.controller",
                "magnet_provider.provider_attempt_recovery",
                "magnet_provider.provider_process",
                "magnet_provider.provider_supervision",
            }
        )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


if __name__ == "__main__":
    unittest.main()
