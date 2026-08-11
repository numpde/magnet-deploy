"""Keep terminal delivery independent of process lifecycle owners."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_DELIVERY = _PROVIDER_ROOT / "terminal_delivery.py"


class TerminalDeliveryPostureTests(unittest.TestCase):
    def test_delivery_and_reconciliation_use_the_fingerprint_helper(self) -> None:
        tree = _parse(_DELIVERY)
        for function_name in (
            "deliver_terminal_command",
            "_terminal_reconciliation_for_command",
        ):
            with self.subTest(function=function_name):
                function = _function(tree, function_name)
                calls = [
                    node
                    for node in ast.walk(function)
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "terminal_command_sha256"
                ]
                self.assertEqual(len(calls), 1)

        hash_names = {
            alias.asname or alias.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module == "hashlib"
            for alias in node.names
            if alias.name == "sha256"
        }
        hash_modules = {
            alias.asname or alias.name
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name == "hashlib"
        }
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Assign)
                    and (
                        isinstance(node.value, ast.Name)
                        and node.value.id in hash_names
                        or isinstance(node.value, ast.Attribute)
                        and isinstance(node.value.value, ast.Name)
                        and node.value.value.id in hash_modules
                        and node.value.attr == "sha256"
                    )
                ):
                    continue
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id not in hash_names:
                        hash_names.add(target.id)
                        changed = True
        parents = {
            child: parent
            for parent in ast.walk(tree)
            for child in ast.iter_child_nodes(parent)
        }
        hash_owners = {
            _enclosing_function(node, parents)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and (
                isinstance(node.func, ast.Name) and node.func.id in hash_names
                or isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in hash_modules
                and node.func.attr == "sha256"
            )
        }
        self.assertEqual(hash_owners, {"terminal_command_sha256"})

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


def _enclosing_function(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
) -> str | None:
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return None

if __name__ == "__main__":
    unittest.main()
