"""Keep generic provider identity independent of runner deployment facts."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_GENERIC_MODULES = (
    "analysis_contract.py",
    "analysis_lane.py",
    "analysis_lane_service.py",
    "analysis_runtime.py",
    "attempt_observation.py",
    "controller.py",
    "provider_cleanup.py",
    "provider_protocol.py",
    "provider_process.py",
    "provider_status.py",
    "provider_supervision.py",
    "terminal_delivery.py",
)
_RUNNER_IDENTITY_NAMES = frozenset({"runner_ref", "runner_contract_id"})


def _runner_identity_authorities() -> tuple[tuple[Path, str], ...]:
    authorities: list[tuple[Path, str]] = []
    for path in _PROVIDER_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            fields = {
                statement.target.id
                for statement in node.body
                if isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
            }
            if _RUNNER_IDENTITY_NAMES <= fields:
                authorities.append((path.relative_to(_PROVIDER_ROOT), node.name))
    return tuple(sorted(authorities))


def _used_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
    return names


class ProviderIdentityPostureTests(unittest.TestCase):
    def test_runner_requirement_is_the_only_runner_identity_authority(self) -> None:
        self.assertEqual(
            _runner_identity_authorities(),
            (
                (
                    Path("analysis_implementation.py"),
                    "RunnerContractRequirement",
                ),
            ),
        )

    def test_generic_execution_modules_do_not_use_runner_identity(self) -> None:
        for module_name in _GENERIC_MODULES:
            path = _PROVIDER_ROOT / module_name
            with self.subTest(module=module_name):
                self.assertEqual(
                    _used_names(path) & _RUNNER_IDENTITY_NAMES,
                    set(),
                )


if __name__ == "__main__":
    unittest.main()
