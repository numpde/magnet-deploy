"""Keep one-lane structural contracts with the modules that own them."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
from magnet_provider.provider_status import ProviderHoldStatus
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_LANE_PATH = _PROVIDER_ROOT / "analysis_lane_service.py"
_CONTROLLER_PATH = _PROVIDER_ROOT / "controller.py"


class AnalysisLaneContractPostureTests(unittest.TestCase):
    def test_client_validators_are_owned_and_only_composed_by_the_lane(self) -> None:
        protocol_tree = _parse(_PROVIDER_ROOT / "provider_protocol.py")
        feed_tree = _parse(_PROVIDER_ROOT / "job_feed.py")
        lane_tree = _parse(_LANE_PATH)

        owned_methods = _function_string_constants(
            protocol_tree, "require_provider_protocol_client"
        ) | _function_string_constants(
            feed_tree, "require_provider_job_feed_client"
        )
        lane_validator = _function(lane_tree, "require_analysis_lane_provider_client")
        self.assertEqual(
            {
                node.func.attr
                for node in ast.walk(lane_validator)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
            },
            {
                "require_provider_protocol_client",
                "require_provider_job_feed_client",
            },
        )
        self.assertFalse(_string_constants(lane_validator) & owned_methods)

    def test_store_and_status_contracts_have_one_declaration_owner(self) -> None:
        declarations = {
            "require_provider_protocol_client": [],
            "require_provider_job_feed_client": [],
            "AnalysisLaneProviderClient": [],
            "AnalysisLaneTerminalStatusBoard": [],
            "require_analysis_lane_terminal_status_board": [],
            "TerminalIntentLoadStore": [],
            "TerminalIntentRetirementStore": [],
            "TerminalIntentRuntimeStore": [],
            "require_terminal_intent_load_store": [],
            "require_terminal_intent_retirement_store": [],
            "require_terminal_intent_store": [],
            "require_terminal_intent_recovery_store": [],
            "require_terminal_intent_runtime_store": [],
            "AnalysisLaneStatusBoard": [],
            "AnalysisLaneControlStatusBoard": [],
            "require_analysis_lane_control_status_board": [],
            "AnalysisLaneHoldStatusBoard": [],
            "require_analysis_lane_hold_status_board": [],
            "AnalysisLaneRecoveryStatusBoard": [],
            "require_analysis_lane_recovery_status_board": [],
            "require_analysis_lane_status_board": [],
            "ProviderHoldStatus": [],
        }
        for source in _production_sources():
            for node in _parse(source).body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                    if node.name in declarations:
                        declarations[node.name].append(source.name)
        self.assertEqual(
            declarations,
            {
                "require_provider_protocol_client": ["provider_protocol.py"],
                "require_provider_job_feed_client": ["job_feed.py"],
                "AnalysisLaneProviderClient": ["analysis_lane_service.py"],
                "AnalysisLaneTerminalStatusBoard": ["provider_status.py"],
                "require_analysis_lane_terminal_status_board": ["provider_status.py"],
                "TerminalIntentLoadStore": ["terminal_intent.py"],
                "TerminalIntentRetirementStore": ["terminal_intent.py"],
                "TerminalIntentRuntimeStore": ["terminal_intent.py"],
                "require_terminal_intent_load_store": ["terminal_intent.py"],
                "require_terminal_intent_retirement_store": ["terminal_intent.py"],
                "require_terminal_intent_store": ["terminal_intent.py"],
                "require_terminal_intent_recovery_store": ["terminal_intent.py"],
                "require_terminal_intent_runtime_store": ["terminal_intent.py"],
                "AnalysisLaneStatusBoard": ["provider_status.py"],
                "AnalysisLaneControlStatusBoard": ["provider_status.py"],
                "require_analysis_lane_control_status_board": ["provider_status.py"],
                "AnalysisLaneHoldStatusBoard": ["provider_status.py"],
                "require_analysis_lane_hold_status_board": ["provider_status.py"],
                "AnalysisLaneRecoveryStatusBoard": ["provider_status.py"],
                "require_analysis_lane_recovery_status_board": ["provider_status.py"],
                "require_analysis_lane_status_board": ["provider_status.py"],
                "ProviderHoldStatus": ["provider_status.py"],
            },
        )
        lane_declarations = {
            node.name
            for node in _parse(_LANE_PATH).body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        }
        self.assertIn("AnalysisLaneProviderClient", lane_declarations)
        self.assertNotIn("AnalysisLaneStatusBoard", lane_declarations)

    def test_selected_job_owner_interprets_terminal_membership(self) -> None:
        controller_tree = _parse(_CONTROLLER_PATH)
        selected = _function(controller_tree, "_run_selected_job")
        called_attributes = {
            node.func.attr
            for node in ast.walk(selected)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertIn("is_authoritative_terminal_outcome", called_attributes)
        self.assertIn("is_terminal_reconciliation_evidence", called_attributes)
        self.assertFalse(
            _contains_closed_membership_literal(
                selected,
                {
                    "AttemptCompleteReceipt",
                    "AttemptFailReceipt",
                    "JobCancelled",
                },
            )
        )
        self.assertFalse(
            _contains_closed_membership_literal(
                selected,
                {"CompleteReconciliationNeeded", "FailReconciliationNeeded"},
            )
        )
        lane_source = _LANE_PATH.read_text(encoding="utf-8")
        self.assertNotIn("is_authoritative_terminal_outcome", lane_source)
        self.assertNotIn("is_terminal_reconciliation_evidence", lane_source)

    def test_lane_contains_no_hold_wire_vocabulary(self) -> None:
        self.assertFalse(
            _string_constants(_parse(_LANE_PATH))
            & {status.value for status in ProviderHoldStatus}
        )

    def test_terminal_command_fingerprint_has_one_production_derivation(self) -> None:
        for name in ("controller.py", "analysis_lane_service.py"):
            tree = _parse(_PROVIDER_ROOT / name)
            self.assertNotIn("hashlib", _imported_modules(tree))
            self.assertFalse(
                any(
                    isinstance(node, ast.Call)
                    and (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "sha256"
                        or isinstance(node.func, ast.Attribute)
                        and node.func.attr == "sha256"
                    )
                    for node in ast.walk(tree)
                )
            )

        declaration_sites = []
        for source in _PROVIDER_ROOT.glob("*.py"):
            if any(
                isinstance(node, ast.FunctionDef)
                and node.name == "terminal_command_sha256"
                for node in _parse(source).body
            ):
                declaration_sites.append(source.name)
        self.assertEqual(declaration_sites, ["terminal_intent.py"])


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    core = tuple(_PROVIDER_ROOT.glob("*.py"))
    models = tuple((_REVIEWED_ROOT / "models").glob("**/*.py"))
    product = tuple(_PRODUCT_ROOT.glob("*.py"))
    if not core or not models or not product:
        raise AssertionError("production source inventory is incomplete")
    return (*core, *models, *product)


def _function(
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


def _function_string_constants(tree: ast.Module, name: str) -> set[str]:
    return _string_constants(_function(tree, name))


def _string_constants(tree: ast.AST) -> set[str]:
    return {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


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
