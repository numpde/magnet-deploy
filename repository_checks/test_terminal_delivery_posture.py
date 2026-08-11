"""Keep live terminal command delivery singular and dependency-light."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_DELIVERY = _PROVIDER_ROOT / "terminal_delivery.py"


class TerminalDeliveryPostureTests(unittest.TestCase):
    def test_public_live_delivery_surface_has_one_owner(self) -> None:
        names = {
            "TerminalCommand",
            "TerminalRedeliveryWait",
            "is_terminal_command",
            "terminal_command_sha256",
            "TerminalDeliveryProviderClient",
            "require_terminal_delivery_provider_client",
            "deliver_terminal_command",
            "is_terminal_delivery_uncertainty",
        }
        owners = {name: [] for name in names}
        for source in _PROVIDER_ROOT.glob("*.py"):
            for node in _parse(source).body:
                declared = _declaration_name(node)
                if declared in owners:
                    owners[declared].append(source.name)
        self.assertEqual(
            owners,
            {name: ["terminal_delivery.py"] for name in names},
        )

    def test_controller_uses_one_private_delivery_module(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "controller.py")
        imports = {
            alias.name: alias.asname
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertEqual(
            imports.get("magnet_provider.terminal_delivery"),
            "_terminal_delivery",
        )
        calls = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "_terminal_delivery"
        }
        self.assertIn("deliver_terminal_command", calls)
        self.assertIn("is_terminal_delivery_uncertainty", calls)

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

    def test_terminal_response_parsing_has_closed_production_owners(self) -> None:
        expected = {
            "parse_attempt_complete_response": {"terminal_delivery.py"},
            "parse_attempt_fail_response": {
                "provider_attempt_recovery.py",
                "terminal_delivery.py",
            },
        }
        for parser, owners in expected.items():
            actual = {
                source.name
                for source in _PROVIDER_ROOT.glob("*.py")
                if any(
                    isinstance(node, ast.Call)
                    and (
                        isinstance(node.func, ast.Name)
                        and node.func.id == parser
                        or isinstance(node.func, ast.Attribute)
                        and node.func.attr == parser
                    )
                    for node in ast.walk(_parse(source))
                )
            }
            self.assertEqual(actual, owners)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _declaration_name(node: ast.stmt) -> str | None:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return None


if __name__ == "__main__":
    unittest.main()
