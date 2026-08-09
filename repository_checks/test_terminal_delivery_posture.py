"""Keep durable terminal command delivery singular and dependency-light."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PUBLIC_NAMES = frozenset(
    {
        "TerminalIntentStoreRetryWait",
        "TerminalRedeliveryWait",
        "retain_terminal_command",
        "retire_terminal_intent",
        "retain_and_deliver_terminal_command",
        "deliver_retained_terminal_intent",
        "terminal_intent_matches_replayable_reconciliation",
    }
)
_MOVED_CONTROLLER_HELPERS = frozenset(
    {
        "_terminal_delivery_reconciliation_reason",
        "_TerminalDeliveryCall",
        "_TerminalAdapterRaised",
        "_deliver_terminal",
        "_deliver_terminal_intent",
        "deliver_retained_terminal_intent",
        "_report_terminal_store_failure",
        "_terminal_reconciliation_for_command",
    }
)
_ALLOWED_DEPENDENCIES = frozenset(
    {
        "magnet_provider.attempt_outcome",
        "magnet_provider.provider_event_logging",
        "magnet_provider.provider_events",
        "magnet_provider.provider_protocol",
        "magnet_provider.run_outcome",
        "magnet_provider.terminal_intent",
    }
)
_FORBIDDEN_DEPENDENCIES = frozenset(
    {
        "magnet_provider.analysis_contract",
        "magnet_provider.analysis_lane",
        "magnet_provider.analysis_lane_service",
        "magnet_provider.attempt_observation",
        "magnet_provider.controller",
        "magnet_provider.job_feed",
        "magnet_provider.provider_process",
        "magnet_provider.provider_status",
        "magnet_provider.provider_supervision",
    }
)


class TerminalDeliveryPostureTests(unittest.TestCase):
    def test_public_surface_has_one_declaration_owner(self) -> None:
        declarations = {name: [] for name in _PUBLIC_NAMES}
        for source in _production_sources():
            for node in _parse(source).body:
                name = _declaration_name(node)
                if name in declarations:
                    declarations[name].append(source.name)
        self.assertEqual(
            declarations,
            {name: ["terminal_delivery.py"] for name in _PUBLIC_NAMES},
        )

    def test_controller_declares_no_moved_delivery_helper(self) -> None:
        declared = {
            name
            for node in _parse(_PROVIDER_ROOT / "controller.py").body
            for name in (_declaration_name(node),)
            if name is not None
        }
        self.assertTrue(_MOVED_CONTROLLER_HELPERS.isdisjoint(declared))

    def test_lifecycle_owners_import_one_private_delivery_module(self) -> None:
        for module_name in ("controller.py", "analysis_lane_recovery.py"):
            tree = _parse(_PROVIDER_ROOT / module_name)
            imports = {
                alias.name: alias.asname
                for node in tree.body
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            with self.subTest(module=module_name):
                self.assertEqual(
                    imports.get("magnet_provider.terminal_delivery"),
                    "_terminal_delivery",
                )

        lane_imports = _imported_modules(
            _parse(_PROVIDER_ROOT / "analysis_lane_service.py")
        )
        self.assertNotIn("magnet_provider.terminal_delivery", lane_imports)

    def test_terminal_response_parsing_has_one_production_owner(self) -> None:
        for parser in (
            "parse_attempt_complete_response",
            "parse_attempt_fail_response",
        ):
            consumers = [
                source.name
                for source in _production_sources()
                if _calls_name(_parse(source), parser)
            ]
            with self.subTest(parser=parser):
                self.assertEqual(consumers, ["terminal_delivery.py"])

    def test_terminal_store_lifecycle_calls_have_closed_owners(self) -> None:
        for method in ("retain", "clear"):
            callers = {
                source.name
                for source in _production_sources()
                if _calls_attribute(_parse(source), method)
            }
            with self.subTest(method=method):
                self.assertTrue(callers)
                self.assertTrue(
                    callers <= {"terminal_delivery.py", "terminal_intent.py"}
                )
                self.assertIn("terminal_delivery.py", callers)

    def test_terminal_delivery_capability_is_exact(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        delivery_client = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "TerminalDeliveryProviderClient"
        )
        base_attributes = {
            base.attr
            for base in delivery_client.bases
            if isinstance(base, ast.Attribute)
        }
        self.assertIn("ProviderTerminalMutationClient", base_attributes)
        self.assertNotIn("ProviderAttemptReadClient", base_attributes)

        validator = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "require_terminal_delivery_provider_client"
        )
        validator_calls = _called_attributes(validator)
        self.assertIn("require_provider_terminal_mutation_client", validator_calls)
        self.assertNotIn("require_provider_attempt_read_client", validator_calls)
        self.assertFalse(_calls_attribute(tree, "read_execution_attempt"))
        self.assertNotIn(
            "resolve_completion_conflict_as_job_cancellation",
            _called_attributes(tree),
        )

    def test_terminal_delivery_dependencies_are_exact(self) -> None:
        imported = {
            module
            for module in _imported_modules(
                _parse(_PROVIDER_ROOT / "terminal_delivery.py")
            )
            if module.startswith("magnet_provider.")
        }
        self.assertEqual(imported, _ALLOWED_DEPENDENCIES)
        self.assertTrue(_FORBIDDEN_DEPENDENCIES.isdisjoint(imported))

    def test_no_compatibility_reexport_of_delivery_surface(self) -> None:
        controller = _parse(_PROVIDER_ROOT / "controller.py")
        lane_service = _parse(_PROVIDER_ROOT / "analysis_lane_service.py")
        for tree in (controller, lane_service):
            imported_names = {
                alias.name
                for node in tree.body
                if isinstance(node, ast.ImportFrom)
                for alias in node.names
            }
            assigned_names = {
                target.id
                for node in tree.body
                if isinstance(node, ast.Assign)
                for target in node.targets
                if isinstance(target, ast.Name)
            }
            self.assertTrue(_PUBLIC_NAMES.isdisjoint(imported_names))
            self.assertTrue(_PUBLIC_NAMES.isdisjoint(assigned_names))

    def test_run_one_owns_orchestration_not_retained_delivery(self) -> None:
        root = Path(__file__).parents[1]
        integration = (
            root / "tests" / "integration" / "test_run_one.py"
            if (root / "tests" / "integration" / "test_run_one.py").exists()
            else root / "integration" / "test_run_one.py"
        )
        tree = ast.parse(integration.read_text(encoding="utf-8"))
        self.assertFalse(
            any(
                isinstance(node, ast.Call)
                and (
                    (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "deliver_retained_terminal_intent"
                    )
                    or (
                        isinstance(node.func, ast.Attribute)
                        and node.func.attr == "deliver_retained_terminal_intent"
                    )
                )
                for node in ast.walk(tree)
            )
        )

    def test_terminal_command_membership_has_one_authority(self) -> None:
        consumers = []
        for source in _production_sources():
            tree = _parse(source)
            if _calls_name(tree, "is_terminal_command"):
                consumers.append(source.name)
        self.assertEqual(
            consumers,
            [
                "provider_attempt_recovery.py",
                "terminal_delivery.py",
                "terminal_intent.py",
            ],
        )
        terminal_delivery = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        reconciliation_helper = next(
            node
            for node in terminal_delivery.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_terminal_reconciliation_for_command"
        )
        self.assertIn("is_terminal_command", _called_names(reconciliation_helper))
        membership_tuples = [
            node
            for node in ast.walk(terminal_delivery)
            if isinstance(node, ast.Tuple)
            and {
                element.id
                for element in node.elts
                if isinstance(element, ast.Name)
            }
            >= {"PreparedAttemptComplete", "PreparedAttemptFail"}
        ]
        self.assertEqual(len(membership_tuples), 0)

    def test_authoritative_terminal_membership_uses_run_outcome_authority(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        self.assertIn("is_authoritative_terminal_outcome", _called_attributes(tree))
        self.assertFalse(
            _contains_closed_membership_literal(
                tree,
                {
                    "AttemptCompleteReceipt",
                    "AttemptFailReceipt",
                    "JobCancelled",
                },
            )
        )

    def test_replayability_predicate_is_consumed_by_selected_job_owner(self) -> None:
        controller = _parse(_PROVIDER_ROOT / "controller.py")
        terminal_delivery = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        declarations = [
            source.name
            for source in _production_sources()
            if any(
                isinstance(node, ast.FunctionDef)
                and node.name == "terminal_intent_matches_replayable_reconciliation"
                for node in _parse(source).body
            )
        ]
        self.assertEqual(declarations, ["terminal_delivery.py"])

        controller_attrs = {
            node.attr
            for node in ast.walk(controller)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_terminal_delivery"
        }
        self.assertIn(
            "terminal_intent_matches_replayable_reconciliation",
            controller_attrs,
        )
        lane_attrs = {
            node.attr
            for node in ast.walk(_parse(_PROVIDER_ROOT / "analysis_lane_service.py"))
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "_terminal_delivery"
        }
        self.assertEqual(lane_attrs, set())

        predicate = next(
            node
            for node in terminal_delivery.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "terminal_intent_matches_replayable_reconciliation"
        )
        construction_calls = [
            node
            for node in ast.walk(predicate)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_terminal_reconciliation_for_command"
        ]
        self.assertEqual(len(construction_calls), 1)
        self.assertFalse(
            {
                node.attr
                for node in ast.walk(predicate)
                if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "evidence"
            }
            & {
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
            }
        )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    return tuple(sorted(_PROVIDER_ROOT.glob("*.py")))


def _declaration_name(node: ast.stmt) -> str | None:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return node.name
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
        if isinstance(target, ast.Name):
            return target.id
    return None


def _calls_name(tree: ast.AST, name: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
        for node in ast.walk(tree)
    )


def _called_names(tree: ast.AST) -> set[str]:
    return {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }


def _called_attributes(tree: ast.AST) -> set[str]:
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


def _calls_attribute(tree: ast.AST, name: str) -> bool:
    return name in _called_attributes(tree)


def _contains_closed_membership_literal(tree: ast.AST, members: set[str]) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Tuple, ast.Set)):
            continue
        names = {
            element.id
            if isinstance(element, ast.Name)
            else element.attr
            if isinstance(element, ast.Attribute)
            else ""
            for element in node.elts
        }
        if members <= names:
            return True
    return False


def _imported_modules(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported


if __name__ == "__main__":
    unittest.main()
