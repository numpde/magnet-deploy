"""Keep provider Attempt startup recovery singular and process-owned."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_ROOT = Path(magnet_provider.__file__).resolve().parent
_RECOVERY = _ROOT / "provider_attempt_recovery.py"
_PROCESS = _ROOT / "provider_process.py"
_PUBLIC_OPERATION = "recover_interrupted_provider_attempts"


class ProviderAttemptRecoveryPostureTests(unittest.TestCase):
    def test_public_recovery_operation_has_one_production_owner(self) -> None:
        owners = [
            source.name
            for source in _production_sources()
            if any(
                isinstance(node, ast.AsyncFunctionDef)
                and node.name == _PUBLIC_OPERATION
                for node in _parse(source).body
            )
        ]
        self.assertEqual(owners, ["provider_attempt_recovery.py"])

    def test_process_lifecycle_orders_lane_recovery_inventory_and_activation(self) -> None:
        tree = _parse(_PROCESS)
        imports = {
            alias.name: alias.asname
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertEqual(
            imports.get("magnet_provider.provider_attempt_recovery"),
            "_attempt_recovery",
        )
        lifecycle = next(
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_run_provider_lifecycle"
        )
        calls = [
            node
            for node in ast.walk(lifecycle)
            if isinstance(node, ast.Call)
        ]
        lane_recovery = next(
            node
            for node in calls
            if isinstance(node.func, ast.Attribute)
            and node.func.attr == "recover_terminal_intent"
        )
        process_recovery = next(
            node
            for node in calls
            if isinstance(node.func, ast.Attribute)
            and node.func.attr == _PUBLIC_OPERATION
        )
        lane_run = next(
            node
            for node in ast.walk(lifecycle)
            if isinstance(node, ast.Attribute) and node.attr == "run"
        )
        self.assertLess(lane_recovery.lineno, process_recovery.lineno)
        self.assertLess(process_recovery.lineno, lane_run.lineno)

    def test_recovery_dependencies_are_narrow_and_have_no_age_policy(self) -> None:
        imported: set[str] = set()
        for node in _parse(_RECOVERY).body:
            if isinstance(node, ast.Import):
                imported.update(
                    alias.name
                    for alias in node.names
                    if alias.name.startswith("magnet_provider.")
                )
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and node.module.startswith("magnet_provider.")
            ):
                imported.add(node.module)
        source = _RECOVERY.read_text(encoding="utf-8")
        self.assertNotIn("started_at", source)
        self.assertNotRegex(source, r"class .*?(Manager|Registry|StateMachine)")
        self.assertNotIn("cursor_journal", source)
        self.assertFalse(
            {
                "magnet_provider.analysis_lane_service",
                "magnet_provider.analysis_lane_control",
                "magnet_provider.analysis_runtime",
                "magnet_provider.controller",
                "magnet_provider.job_feed",
                "magnet_provider.provider_process",
                "magnet_provider.provider_supervision",
            }
            & imported
        )

    def test_process_owns_one_dedicated_private_terminal_slot(self) -> None:
        source = _PROCESS.read_text(encoding="utf-8")
        self.assertIn(
            '".startup-attempt-recovery-terminal-intent.v1.json"',
            source,
        )
        tree = ast.parse(source)
        declarations = [
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "_ATTEMPT_RECOVERY_TERMINAL_INTENT_SLOT"
                for target in node.targets
            )
        ]
        self.assertEqual(len(declarations), 1)
        self.assertIn("discover_file_terminal_intent_slots", source)
        recovery = _parse(_RECOVERY)
        operation = next(
            node
            for node in recovery.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == _PUBLIC_OPERATION
        )
        keyword_names = {argument.arg for argument in operation.args.kwonlyargs}
        self.assertIn("receipt_only_terminal_intents", keyword_names)
        self.assertIn("startup_cleanup_terminal_intents", keyword_names)
        self.assertNotIn("retained_terminal_intents", keyword_names)
        process_source = source
        self.assertIn(
            "receipt_only_attempt_recovery_terminal_intents",
            process_source,
        )
        self.assertIn("startup_cleanup_terminal_intents", process_source)

    def test_direct_focused_calls_have_one_test_owner(self) -> None:
        owners = []
        for source in _test_sources():
            if any(
                isinstance(node, ast.Call)
                and (
                    (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == _PUBLIC_OPERATION
                    )
                    or (
                        isinstance(node.func, ast.Name)
                        and node.func.id == _PUBLIC_OPERATION
                    )
                )
                for node in ast.walk(_parse(source))
            ):
                owners.append(source.name)
        self.assertEqual(owners, ["test_provider_attempt_recovery.py"])


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    return tuple(sorted(_ROOT.glob("*.py")))


def _test_sources() -> tuple[Path, ...]:
    return tuple(
        sorted(
            (
                *Path("/test-suites/unit").glob("**/*.py"),
                *Path("/test-suites/integration").glob("**/*.py"),
            )
        )
    )


if __name__ == "__main__":
    unittest.main()
