"""Keep Attempt observation singular across deployed provider runtime code."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_MODEL_PROVIDER_RUNTIME_ROOTS = tuple(
    sorted(
        (_REVIEWED_ROOT / "models").glob(
            "*/provider/magnet_provider_bindings"
        )
    )
)
_OBSERVATION_NAMES = frozenset(
    {
        "AttemptObservationAvailability",
        "AttemptObservationWait",
        "JobCancellationObserved",
        "AttemptExpiredObserved",
        "AttemptTerminalObserved",
        "ClosedAttemptObservation",
        "AttemptObservationError",
        "RunningAttemptObservation",
        "begin_attempt_observation",
    }
)
_ALLOWED_OBSERVATION_DEPENDENCIES = frozenset(
    {
        "magnet_provider.attempt_read",
        "magnet_provider.provider_protocol",
    }
)


class AttemptObservationPostureTests(unittest.TestCase):
    def test_runtime_source_scope_is_provider_owned(self) -> None:
        labels = tuple(
            _source_label(source) for source in _provider_runtime_sources()
        )
        model_labels = tuple(
            label for label in labels if label.startswith("models/")
        )

        self.assertTrue(model_labels)
        self.assertTrue(
            all(
                "/provider/magnet_provider_bindings/" in f"/{label}"
                for label in model_labels
            )
        )
        self.assertFalse(
            any("/proof/" in f"/{label}/" for label in labels)
        )

    def test_observation_values_have_one_declaration_owner(self) -> None:
        declarations = {name: [] for name in _OBSERVATION_NAMES}
        for source in _provider_runtime_sources():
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

    def test_controller_is_the_only_observation_campaign_consumer(self) -> None:
        controller = _parse(_PROVIDER_ROOT / "controller.py")
        terminal_delivery = _parse(_PROVIDER_ROOT / "terminal_delivery.py")
        campaign_calls = {
            name: _module_alias_attributes(
                _function(controller, name), "_attempt_observation"
            ).count("begin_attempt_observation")
            for name in (
                "_race_analysis_with_attempt_observation",
                "_deliver_terminal_command_with_conflict_confirmation",
            )
        }

        self.assertEqual(
            campaign_calls,
            {
                "_race_analysis_with_attempt_observation": 1,
                "_deliver_terminal_command_with_conflict_confirmation": 1,
            },
        )
        self.assertNotIn(
            "magnet_provider.attempt_observation",
            _imported_modules(terminal_delivery),
        )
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
        self.assertFalse(
            {
                "report_attempt_observation_availability",
                "wait_before_attempt_observation",
            }
            & {
                node.name
                for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef)
            }
        )

    def test_attempt_snapshot_readers_are_closed_campaign_owners(self) -> None:
        readers = []
        for source in _provider_runtime_sources():
            tree = _parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "read_execution_attempt"
                for node in ast.walk(tree)
            ):
                readers.append(_source_label(source))

        self.assertEqual(
            readers,
            ["attempt_observation.py", "provider_attempt_recovery.py"],
        )

    def test_attempt_response_parsing_has_one_campaign_consumer(self) -> None:
        consumers = []
        for source in _provider_runtime_sources():
            tree = _parse(source)
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "parse_attempt_read_response"
                for node in ast.walk(tree)
            ):
                consumers.append(_source_label(source))

        self.assertEqual(
            consumers,
            ["attempt_observation.py", "provider_attempt_recovery.py"],
        )

    def test_snapshot_lifecycle_interpretation_has_closed_owners(self) -> None:
        interpreters = []
        for source in _provider_runtime_sources():
            if source in {
                _PROVIDER_ROOT / "attempt_read.py",
                _PROVIDER_ROOT / "provider_events.py",
            }:
                continue
            tree = _parse(source)
            attributes = {
                node.attr
                for node in ast.walk(tree)
                if isinstance(node, ast.Attribute)
            }
            if attributes & {"attempt_state", "job_state"}:
                interpreters.append(_source_label(source))

        self.assertEqual(
            interpreters,
            ["attempt_observation.py", "provider_attempt_recovery.py"],
        )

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
            }.isdisjoint(imported)
        )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _function(tree: ast.Module, name: str) -> ast.AsyncFunctionDef:
    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one async function named {name}")
    return matches[0]


def _provider_runtime_sources() -> tuple[Path, ...]:
    # Model proof fixtures are executed only by the disposable test image and
    # may deliberately call production validators to prove authored peer
    # responses. Runtime ownership is enforced across the provider package,
    # selected product package, and model provider-binding packages that enter
    # the deployable provider image.
    sources = [
        *_PROVIDER_ROOT.glob("*.py"),
        *_PRODUCT_ROOT.glob("*.py"),
    ]
    for root in _MODEL_PROVIDER_RUNTIME_ROOTS:
        sources.extend(root.glob("**/*.py"))
    return tuple(sorted(sources))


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
