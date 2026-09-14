"""Keep Server A adapters and Job-feed parsing independent of the controller."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_ALLOWED_PROTOCOL_DEPENDENCIES = frozenset(
    {
        "magnet_provider._nmr_api_failures",
        "magnet_provider.attempt_outcome",
        "magnet_provider.attempt_progress",
        "magnet_provider.attempt_start",
    }
)


class ProviderProtocolPostureTests(unittest.TestCase):
    def test_adapters_and_feed_do_not_import_controller(self) -> None:
        for name in ("provider_http.py", "job_feed.py"):
            with self.subTest(name=name):
                self.assertNotIn(
                    "magnet_provider.controller",
                    _imported_modules(_parse(_PROVIDER_ROOT / name)),
                )

    def test_protocol_has_only_dependency_light_provider_imports(self) -> None:
        source = _PROVIDER_ROOT / "provider_protocol.py"
        imported = {
            module
            for module in _imported_modules(_parse(source))
            if module.startswith("magnet_provider.")
        }

        self.assertEqual(imported, _ALLOWED_PROTOCOL_DEPENDENCIES)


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
