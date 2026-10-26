"""Keep analysis execution below selected-Job lifecycle orchestration."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_ROOT = Path(magnet_provider.__file__).resolve().parent
_EXECUTION = _ROOT / "analysis_execution.py"
_ALLOWED_PROVIDER_DEPENDENCIES = {
    "magnet_provider.analysis_contract",
    "magnet_provider.attempt_progress",
    "magnet_provider.provider_event_logging",
    "magnet_provider.provider_events",
    "magnet_provider.attempt_observation",
    "magnet_provider.diagnostic_text",
}


class AnalysisExecutionPostureTests(unittest.TestCase):
    def test_execution_does_not_depend_on_lifecycle_owners(self) -> None:
        imported = {
            dependency
            for dependency in _imported_modules(_parse(_EXECUTION))
            if dependency.startswith("magnet_provider.")
        }
        self.assertEqual(imported, _ALLOWED_PROVIDER_DEPENDENCIES)

    def test_execution_calls_no_task_scheduler_or_policy_refresh(self) -> None:
        tree = _parse(_EXECUTION)
        aliases = _import_aliases(tree)
        calls = {
            _resolved_name(node.func, aliases)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        }
        self.assertEqual(
            {
                call
                for call in calls
                if call is not None
                and call.rsplit(".", 1)[-1]
                in {"create_task", "ensure_future", "Task"}
            },
            set(),
        )
        self.assertNotIn(
            "magnet_provider.provider_event_logging.ProviderEventLogging.load",
            calls,
        )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> set[str]:
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for imported in node.names:
                aliases[imported.asname or imported.name] = imported.name
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            for imported in node.names:
                aliases[imported.asname or imported.name] = (
                    f"{node.module}.{imported.name}"
                )
    return aliases


def _resolved_name(node: ast.expr, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        owner = _resolved_name(node.value, aliases)
        return node.attr if owner is None else f"{owner}.{node.attr}"
    return None


if __name__ == "__main__":
    unittest.main()
