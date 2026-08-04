"""Keep Attempt observation singular and independent of its consumers."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_OBSERVATION_NAMES = frozenset(
    {
        "AttemptObservationAvailability",
        "AttemptObservationWait",
        "JobCancellationObserved",
        "AttemptTerminalObserved",
        "ClosedAttemptObservation",
        "AttemptObservationError",
        "RunningAttemptObservation",
        "begin_attempt_observation",
        "resolve_completion_conflict_as_job_cancellation",
    }
)
_ALLOWED_OBSERVATION_DEPENDENCIES = frozenset(
    {
        "magnet_provider.attempt_read",
        "magnet_provider.provider_protocol",
    }
)


class AttemptObservationPostureTests(unittest.TestCase):
    def test_observation_values_have_one_declaration_owner(self) -> None:
        declarations = {name: [] for name in _OBSERVATION_NAMES}
        for source in _production_sources():
            for node in _parse(source).body:
                name = _declaration_name(node)
                if name in declarations:
                    declarations[name].append(_source_label(source))

        self.assertEqual(
            declarations,
            {
                name: ["attempt_observation.py"]
                for name in _OBSERVATION_NAMES
            },
        )

    def test_observation_consumers_use_the_owned_operations_once(self) -> None:
        controller = _parse(_PROVIDER_ROOT / "controller.py")
        terminal_delivery = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        controller_attributes = _module_alias_attributes(
            controller, "_attempt_observation"
        )
        delivery_attributes = _module_alias_attributes(
            terminal_delivery, "_attempt_observation"
        )

        self.assertEqual(controller_attributes.count("begin_attempt_observation"), 1)
        self.assertNotIn(
            "resolve_completion_conflict_as_job_cancellation",
            controller_attributes,
        )
        self.assertEqual(
            delivery_attributes.count(
                "resolve_completion_conflict_as_job_cancellation"
            ),
            1,
        )
        self.assertNotIn("begin_attempt_observation", delivery_attributes)
        for tree in (controller, terminal_delivery):
            self.assertNotIn(
                "magnet_provider.attempt_read",
                _imported_modules(tree),
            )

    def test_terminal_delivery_does_not_observe_attempts_itself(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        self.assertFalse(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_execution_attempt"
                for node in ast.walk(tree)
            )
        )
        attributes = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
        }
        self.assertTrue({"attempt_state", "job_state"}.isdisjoint(attributes))

    def test_analysis_lane_service_owns_only_process_callbacks(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "analysis_lane_service.py")
        self.assertNotIn(
            "magnet_provider.attempt_read",
            _imported_modules(tree),
        )
        self.assertFalse(
            any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_execution_attempt"
                for node in ast.walk(tree)
            )
        )
        methods = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
        }
        self.assertTrue(
            {
                "report_attempt_observation_availability",
                "wait_before_attempt_observation",
            }
            <= methods
        )

    def test_attempt_snapshot_has_one_production_reader(self) -> None:
        readers = []
        for source in _production_sources():
            tree = _parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_execution_attempt"
                for node in ast.walk(tree)
            ):
                readers.append(_source_label(source))

        self.assertEqual(readers, ["attempt_observation.py"])

    def test_attempt_response_parsing_has_one_campaign_consumer(self) -> None:
        consumers = []
        for source in _production_sources():
            tree = _parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "parse_attempt_read_response"
                for node in ast.walk(tree)
            ):
                consumers.append(_source_label(source))

        self.assertEqual(consumers, ["attempt_observation.py"])

    def test_snapshot_lifecycle_interpretation_has_one_owner(self) -> None:
        interpreters = []
        for source in _production_sources():
            if source == _PROVIDER_ROOT / "attempt_read.py":
                continue
            tree = _parse(source)
            attributes = {
                node.attr
                for node in ast.walk(tree)
                if isinstance(node, ast.Attribute)
            }
            if attributes & {"attempt_state", "job_state"}:
                interpreters.append(_source_label(source))

        self.assertEqual(interpreters, ["attempt_observation.py"])

    def test_observation_owner_is_dependency_light(self) -> None:
        imported = {
            module
            for module in _imported_modules(
                _parse(_PROVIDER_ROOT / "attempt_observation.py")
            )
            if module.startswith("magnet_provider.")
        }
        self.assertEqual(imported, _ALLOWED_OBSERVATION_DEPENDENCIES)

    def test_observation_owner_does_not_import_lifecycle_consumers(self) -> None:
        imported = _imported_modules(
            _parse(_PROVIDER_ROOT / "attempt_observation.py")
        )
        self.assertTrue(
            {
                "magnet_provider.analysis_contract",
                "magnet_provider.analysis_lane_service",
                "magnet_provider.controller",
                "magnet_provider.provider_process",
                "magnet_provider.provider_status",
                "magnet_provider.terminal_delivery",
                "magnet_provider.terminal_intent",
            }.isdisjoint(imported)
        )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    return tuple(
        sorted(
            (
                *_PROVIDER_ROOT.glob("*.py"),
                *(_REVIEWED_ROOT / "models").glob("**/*.py"),
                *_PRODUCT_ROOT.glob("*.py"),
            )
        )
    )


def _source_label(source: Path) -> str:
    if source.parent in {_PROVIDER_ROOT, _PRODUCT_ROOT}:
        return source.name
    return str(source.relative_to(_REVIEWED_ROOT))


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


def _module_alias_attributes(tree: ast.AST, alias: str) -> list[str]:
    return [
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == alias
    ]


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
