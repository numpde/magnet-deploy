"""Keep exact pacing invocation and concrete wait selection single-source."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent


class ProviderPacingPostureTests(unittest.TestCase):
    def test_pacing_ports_are_directly_invoked_only_by_the_exact_result_boundary(
        self,
    ) -> None:
        direct_calls = [
            (path.name, function.name)
            for path in sorted(_PROVIDER_ROOT.glob("*.py"))
            for function in _functions(_parse(path))
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and (
                isinstance(node.func, ast.Name)
                and node.func.id == "pace"
                or isinstance(node.func, ast.Attribute)
                and node.func.attr == "pace"
            )
        ]
        self.assertEqual(
            direct_calls,
            [("provider_pacing.py", "call_provider_pace")],
        )

    def test_only_the_process_root_directly_imports_the_concrete_wait(self) -> None:
        importers: set[str] = set()
        attribute_users: set[str] = set()
        for path in sorted(_PROVIDER_ROOT.glob("*.py")):
            tree = _parse(path)
            module_aliases = {
                alias.asname or alias.name
                for node in tree.body
                if isinstance(node, ast.Import)
                for alias in node.names
                if alias.name == "magnet_provider.provider_pacing"
            }
            if any(
                isinstance(node, ast.ImportFrom)
                and node.module == "magnet_provider.provider_pacing"
                and any(alias.name == "paced_wait" for alias in node.names)
                for node in tree.body
            ):
                importers.add(path.name)
            if any(
                isinstance(node, ast.Attribute)
                and node.attr == "paced_wait"
                and isinstance(node.value, ast.Name)
                and node.value.id in module_aliases
                for node in ast.walk(tree)
            ):
                attribute_users.add(path.name)

        self.assertEqual(importers | attribute_users, {"provider_process.py"})


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _functions(
    tree: ast.Module,
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]:
    functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append(node)
        elif isinstance(node, ast.ClassDef):
            functions.extend(
                statement
                for statement in node.body
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
    return tuple(functions)


if __name__ == "__main__":
    unittest.main()
