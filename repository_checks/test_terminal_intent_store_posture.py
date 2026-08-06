"""Keep terminal-intent capabilities exact, structural, and wrapper-free."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_TERMINAL_INTENT = _PROVIDER_ROOT / "terminal_intent.py"
_DELIVERY = _PROVIDER_ROOT / "terminal_delivery.py"
_RECOVERY = _PROVIDER_ROOT / "analysis_lane_recovery.py"
_SERVICE = _PROVIDER_ROOT / "analysis_lane_service.py"
_CONTROLLER = _PROVIDER_ROOT / "controller.py"


class TerminalIntentStorePostureTests(unittest.TestCase):
    def test_each_store_operation_has_one_protocol_declaration_owner(self) -> None:
        tree = _parse(_TERMINAL_INTENT)
        protocols = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and node.name.startswith("TerminalIntent")
            and node.name.endswith("Store")
        }
        expected = {
            "load": "TerminalIntentLoadStore",
            "clear": "TerminalIntentRetirementStore",
            "retain": "TerminalIntentStore",
            "acquire_runtime_ownership": "TerminalIntentRecoveryStore",
            "close": "TerminalIntentRuntimeStore",
        }
        declarations = {
            operation: [
                protocol_name
                for protocol_name, protocol in protocols.items()
                if any(
                    isinstance(node, ast.FunctionDef) and node.name == operation
                    for node in protocol.body
                )
            ]
            for operation in expected
        }
        self.assertEqual(
            declarations,
            {operation: [owner] for operation, owner in expected.items()},
        )

    def test_protocol_inheritance_matches_capability_composition(self) -> None:
        tree = _parse(_TERMINAL_INTENT)
        classes = {
            node.name: node
            for node in tree.body
            if isinstance(node, ast.ClassDef)
        }
        self.assertEqual(_base_names(classes["TerminalIntentLoadStore"]), ["Protocol"])
        self.assertEqual(
            _base_names(classes["TerminalIntentRetirementStore"]), ["Protocol"]
        )
        self.assertEqual(
            _base_names(classes["TerminalIntentStore"]),
            ["TerminalIntentRetirementStore", "Protocol"],
        )
        self.assertEqual(
            _base_names(classes["TerminalIntentRecoveryStore"]),
            [
                "TerminalIntentLoadStore",
                "TerminalIntentRetirementStore",
                "Protocol",
            ],
        )
        self.assertEqual(
            _base_names(classes["TerminalIntentRuntimeStore"]),
            ["TerminalIntentStore", "TerminalIntentRecoveryStore", "Protocol"],
        )

    def test_composite_validators_delegate_without_method_inventory_duplication(self) -> None:
        tree = _parse(_TERMINAL_INTENT)
        expectations = {
            "require_terminal_intent_load_store": (set(), {"load"}),
            "require_terminal_intent_retirement_store": (set(), {"clear"}),
            "require_terminal_intent_store": (
                {"require_terminal_intent_retirement_store"},
                {"retain"},
            ),
            "require_terminal_intent_recovery_store": (
                {
                    "require_terminal_intent_load_store",
                    "require_terminal_intent_retirement_store",
                },
                {"acquire_runtime_ownership"},
            ),
            "require_terminal_intent_runtime_store": (
                {
                    "require_terminal_intent_store",
                    "require_terminal_intent_recovery_store",
                },
                {"close"},
            ),
        }
        for name, (delegates, owned_names) in expectations.items():
            function = _function(tree, name)
            with self.subTest(validator=name):
                self.assertEqual(
                    {
                        node.func.id
                        for node in ast.walk(function)
                        if isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id.startswith("require_terminal_intent_")
                    },
                    delegates,
                )
                method_names = {
                    node.value
                    for node in ast.walk(function)
                    if isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value
                    in {
                        "load",
                        "clear",
                        "retain",
                        "acquire_runtime_ownership",
                        "close",
                    }
                }
                self.assertEqual(method_names, owned_names)

    def test_consumers_receive_exact_capabilities(self) -> None:
        mapping = (
            (_CONTROLLER, "run_one", "terminal_intents", "TerminalIntentStore"),
            (
                _DELIVERY,
                "deliver_retained_terminal_intent",
                "terminal_intents",
                "TerminalIntentRetirementStore",
            ),
            (
                _DELIVERY,
                "retain_and_deliver_terminal_command",
                "terminal_intents",
                "TerminalIntentStore",
            ),
            (
                _RECOVERY,
                "recover_retained_terminal_intent",
                "terminal_intents",
                "TerminalIntentRecoveryStore",
            ),
            (
                _SERVICE,
                "_retains_exact_replayable_terminal_reconciliation",
                "terminal_intents",
                "TerminalIntentLoadStore",
            ),
            (
                _SERVICE,
                "_admit_serially",
                "terminal_intents",
                "TerminalIntentRuntimeStore",
            ),
            (
                _SERVICE,
                "_run_selected_job",
                "terminal_intents",
                "TerminalIntentRuntimeStore",
            ),
        )
        for path, function_name, parameter_name, expected in mapping:
            function = _any_function(_parse(path), function_name)
            with self.subTest(function=function_name):
                self.assertEqual(
                    _parameter_annotation(function, parameter_name),
                    expected,
                )
        service_class = next(
            node
            for node in _parse(_SERVICE).body
            if isinstance(node, ast.ClassDef)
            and node.name == "AnalysisLaneService"
        )
        field = next(
            node
            for node in service_class.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "terminal_intents"
        )
        self.assertEqual(ast.unparse(field.annotation), "TerminalIntentRuntimeStore")

    def test_recovery_and_retained_delivery_do_not_require_live_retention(self) -> None:
        recovery = _parse(_RECOVERY)
        self.assertFalse(_calls_attribute(recovery, "retain"))
        self.assertFalse(
            {"TerminalIntentStore", "TerminalIntentRuntimeStore"}
            & _referenced_names(recovery)
        )

        retained = _any_function(
            _parse(_DELIVERY), "deliver_retained_terminal_intent"
        )
        self.assertEqual(
            _called_attributes_on_name(retained, "terminal_intents"),
            {"clear"},
        )
        self.assertFalse(
            {"retain", "load", "acquire_runtime_ownership", "close"}
            & _called_attributes_on_name(retained, "terminal_intents")
        )

    def test_replay_inspection_validates_and_invokes_load_only(self) -> None:
        helper = _any_function(
            _parse(_SERVICE),
            "_retains_exact_replayable_terminal_reconciliation",
        )
        self.assertIn(
            "require_terminal_intent_load_store",
            _called_names(helper),
        )
        self.assertEqual(
            _called_attributes_on_name(helper, "terminal_intents"),
            {"load"},
        )

    def test_outcome_membership_has_shared_exact_authorities(self) -> None:
        delivery = _parse(_DELIVERY)
        recovery = _parse(_RECOVERY)
        service = _parse(_SERVICE)
        self.assertIn("is_authoritative_terminal_outcome", _called_attributes(delivery))
        self.assertIn("is_authoritative_terminal_outcome", _called_attributes(recovery))
        self.assertIn("is_authoritative_terminal_outcome", _called_attributes(service))
        self.assertIn(
            "is_terminal_reconciliation_evidence", _called_attributes(recovery)
        )
        self.assertIn(
            "is_terminal_reconciliation_evidence", _called_attributes(service)
        )
        for tree in (delivery, recovery, service):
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
        for tree in (recovery, service):
            self.assertFalse(
                _contains_closed_membership_literal(
                    tree,
                    {
                        "CompleteReconciliationNeeded",
                        "FailReconciliationNeeded",
                    },
                )
            )

    def test_no_terminal_store_wrapper_or_parallel_persistence_object_exists(self) -> None:
        forbidden_fragments = (
            "StoreWrapper",
            "StoreAdapter",
            "StoreProxy",
            "StoreRegistry",
            "CapabilityRegistry",
            "getattr(terminal_intents",
        )
        sources = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (_TERMINAL_INTENT, _DELIVERY, _RECOVERY, _SERVICE)
        )
        for fragment in forbidden_fragments:
            with self.subTest(fragment=fragment):
                self.assertNotIn(fragment, sources)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one function {name}, found {len(matches)}")
    return matches[0]


def _any_function(
    tree: ast.Module,
    name: str,
) -> ast.FunctionDef | ast.AsyncFunctionDef:
    matches = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one function {name}, found {len(matches)}")
    return matches[0]


def _base_names(node: ast.ClassDef) -> list[str]:
    return [ast.unparse(base) for base in node.bases]


def _parameter_annotation(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    parameter: str,
) -> str:
    arguments = (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs)
    match = next(argument for argument in arguments if argument.arg == parameter)
    if match.annotation is None:
        raise AssertionError(f"{function.name}.{parameter} lacks an annotation")
    return ast.unparse(match.annotation)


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


def _called_attributes_on_name(tree: ast.AST, name: str) -> set[str]:
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == name
    }


def _referenced_names(tree: ast.AST) -> set[str]:
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}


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


if __name__ == "__main__":
    unittest.main()
