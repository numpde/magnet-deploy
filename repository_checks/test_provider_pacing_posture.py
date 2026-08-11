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
        direct_calls: list[tuple[str, int]] = []
        for path in sorted(_PROVIDER_ROOT.glob("*.py")):
            tree = _parse(path)
            for function, class_fields in _function_scopes(tree):
                tainted = {
                    argument.arg
                    for argument in (
                        *function.args.posonlyargs,
                        *function.args.args,
                        *function.args.kwonlyargs,
                    )
                    if _annotation_name(argument.annotation) == "ProviderPace"
                }
                _propagate_pacing_aliases(function, tainted, class_fields)
                for node in ast.walk(function):
                    if (
                        isinstance(node, ast.Call)
                        and _is_pacing_reference(node.func, tainted, class_fields)
                    ):
                        direct_calls.append((path.name, node.lineno))

        boundary = _function(_parse(_PROVIDER_ROOT / "provider_pacing.py"), "call_provider_pace")
        expected_call = next(
            node
            for node in ast.walk(boundary)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "pace"
        )
        self.assertEqual(
            direct_calls,
            [("provider_pacing.py", expected_call.lineno)],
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


def _function(
    tree: ast.Module,
    name: str,
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    return next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )


def _function_scopes(
    tree: ast.Module,
) -> tuple[
    tuple[ast.FunctionDef | ast.AsyncFunctionDef, frozenset[str]],
    ...,
]:
    scopes: list[
        tuple[ast.FunctionDef | ast.AsyncFunctionDef, frozenset[str]]
    ] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append((node, frozenset()))
        elif isinstance(node, ast.ClassDef):
            fields = frozenset(
                statement.target.id
                for statement in node.body
                if isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and _annotation_name(statement.annotation) == "ProviderPace"
            )
            scopes.extend(
                (statement, fields)
                for statement in node.body
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
    return tuple(scopes)


def _propagate_pacing_aliases(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    tainted: set[str],
    class_fields: frozenset[str],
) -> None:
    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else (node.target,)
            if value is None or not _is_pacing_reference(value, tainted, class_fields):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in tainted:
                    tainted.add(target.id)
                    changed = True


def _is_pacing_reference(
    node: ast.expr,
    tainted: set[str],
    class_fields: frozenset[str],
) -> bool:
    return (
        isinstance(node, ast.Name) and node.id in tainted
        or isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and node.attr in class_fields
    )


def _annotation_name(annotation: ast.expr | None) -> str | None:
    if isinstance(annotation, ast.Name):
        return annotation.id
    if isinstance(annotation, ast.Attribute):
        return annotation.attr
    return None


if __name__ == "__main__":
    unittest.main()
