"""Keep typed provider-event identity and scalar projection single-source."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.provider_events as events
import magnet_provider_products.default as default_product
from magnet_provider.provider_event_logging import (
    _DEFAULT_EVENT_LEVELS,
    ProviderEventLogging,
)


_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_REVIEWED_ROOT = Path("/reviewed-root")
_SOURCE_ROOT = _REVIEWED_ROOT if _REVIEWED_ROOT.is_dir() else _REPOSITORY_ROOT
_PROVIDER_ROOT = Path(events.__file__).resolve().parent
_PRODUCT_ROOT = (
    Path(default_product.__file__).resolve().parent
    if default_product.__file__ is not None
    else _SOURCE_ROOT
    / "products/default/provider/magnet_provider_products/default"
)
_EVENTS_PATH = _PROVIDER_ROOT / "provider_events.py"
_LOGGING_PATH = _PROVIDER_ROOT / "provider_event_logging.py"
_ALLOWED_EVENT_IMPORTS = {
    "dataclasses",
    "datetime",
    "enum",
    "functools",
    "magnet_provider.protocol_values",
    "re",
    "types",
    "typing",
}


def _production_inventories() -> tuple[tuple[Path, ...], ...]:
    provider = tuple(sorted(_PROVIDER_ROOT.rglob("*.py")))
    models = tuple(
        sorted(
            path
            for provider_root in (_SOURCE_ROOT / "models").glob("*/provider")
            for path in provider_root.rglob("*.py")
        )
    )
    products = tuple(sorted(_PRODUCT_ROOT.rglob("*.py")))
    return provider, models, products


def _production_paths() -> tuple[Path, ...]:
    return tuple(
        sorted(
            path
            for inventory in _production_inventories()
            for path in inventory
        )
    )


def _dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        owner = _dotted_name(node.value)
        return None if owner is None else f"{owner}.{node.attr}"
    return None


class ProviderEventPostureTests(unittest.TestCase):
    def test_production_inventories_are_explicit_and_nonempty(self) -> None:
        for inventory in _production_inventories():
            self.assertTrue(inventory)

    def test_catalogue_and_policy_have_one_complete_authority(self) -> None:
        tree = ast.parse(_EVENTS_PATH.read_text(encoding="utf-8"))
        declarations = {
            node.name
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and any(
                _dotted_name(base) == "ProviderEvent"
                for base in node.bases
            )
        }
        self.assertEqual(
            declarations,
            {event_type.__name__ for event_type in events.PROVIDER_EVENT_TYPES},
        )
        self.assertEqual(
            set(_DEFAULT_EVENT_LEVELS),
            set(events.PROVIDER_EVENT_TYPES),
        )
        self.assertEqual(len(events.PROVIDER_EVENT_TYPES), 54)

        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or node.name not in declarations:
                continue
            assignments = {
                target.id
                for statement in node.body
                if isinstance(statement, ast.Assign)
                for target in statement.targets
                if isinstance(target, ast.Name)
            }
            self.assertIn("EVENT_CODE", assignments)
            if node.name in {"InterpreterRoute", "InterpreterEndpointFailed"}:
                self.assertIn("EVENT_FIELD", assignments)
            else:
                self.assertNotIn("EVENT_FIELD", assignments)

    def test_catalogue_is_dependency_light_and_has_no_generation_machinery(self) -> None:
        tree = ast.parse(_EVENTS_PATH.read_text(encoding="utf-8"))
        imports = {
            imported.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for imported in node.names
        } | {
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        self.assertLessEqual(imports, _ALLOWED_EVENT_IMPORTS)
        self.assertEqual(
            {
                imported
                for imported in imports
                if imported.startswith("magnet_provider.")
            },
            {"magnet_provider.protocol_values"},
        )
        calls = {
            _dotted_name(node.func)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
        }
        self.assertTrue(
            calls.isdisjoint(
                {
                    "asdict",
                    "vars",
                    "setattr",
                    "singledispatch",
                }
            )
        )
        self.assertNotIn("__getattr__", {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)})

    def test_fact_contract_and_conditional_presence_are_catalogue_owned(self) -> None:
        tree = ast.parse(_EVENTS_PATH.read_text(encoding="utf-8"))
        external_field_helper_uses: list[Path] = []
        for path in _production_paths():
            if path == _EVENTS_PATH:
                continue
            other_tree = ast.parse(path.read_text(encoding="utf-8"))
            if any(
                isinstance(node, ast.Name) and node.id == "_event_field"
                for node in ast.walk(other_tree)
            ):
                external_field_helper_uses.append(path)
        self.assertEqual(external_field_helper_uses, [])

        overrides = {
            node.name
            for node in tree.body
            if isinstance(node, ast.ClassDef)
            and any(
                isinstance(statement, ast.FunctionDef)
                and statement.name == "_omitted_fact_names"
                for statement in node.body
            )
        }
        self.assertEqual(overrides, {"ProviderEvent", "ProgressUnconfirmed"})
        concrete_names = {
            event_type.__name__ for event_type in events.PROVIDER_EVENT_TYPES
        }
        for function_name in {"render_provider_event", "_render_event_message"}:
            renderer = next(
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef)
                and node.name == function_name
            )
            referenced_names = {
                node.id
                for node in ast.walk(renderer)
                if isinstance(node, ast.Name)
            }
            self.assertTrue(concrete_names.isdisjoint(referenced_names))

    def test_catalogue_count_and_rendered_state_are_not_production_facts(self) -> None:
        tree = ast.parse(_EVENTS_PATH.read_text(encoding="utf-8"))
        validator = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_validate_catalogue"
        )
        self.assertNotIn(
            54,
            {
                node.value
                for node in ast.walk(validator)
                if isinstance(node, ast.Constant) and type(node.value) is int
            },
        )
        for event_type in events.PROVIDER_EVENT_TYPES:
            self.assertTrue(
                all(
                    "render" not in event_fact.name
                    and "message" not in event_fact.name
                    for event_fact in event_type.__dataclass_fields__.values()
                )
            )

    def test_logging_surface_has_only_snapshot_and_emission(self) -> None:
        self.assertEqual(
            tuple(ProviderEventLogging.__dataclass_fields__),
            ("_destinations",),
        )
        event_codes = {event_type.EVENT_CODE for event_type in events.PROVIDER_EVENT_TYPES}
        self.assertTrue(
            event_codes.isdisjoint(
                name
                for name in ProviderEventLogging.__dict__
                if callable(getattr(ProviderEventLogging, name, None))
            )
        )

    def test_producers_neither_render_identity_nor_call_event_destinations(self) -> None:
        findings: list[str] = []
        for path in _production_paths():
            if path in {_EVENTS_PATH, _LOGGING_PATH}:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        node.targets
                        if isinstance(node, ast.Assign)
                        else (node.target,)
                    )
                    if any(
                        isinstance(target, ast.Name)
                        and target.id in {"provider_event", "interpreter_event"}
                        for target in targets
                    ):
                        findings.append(f"{path}:{node.lineno}: event identity local")
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if "provider_event=" in node.value or "interpreter_event=" in node.value:
                        findings.append(f"{path}:{node.lineno}: rendered event identity")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    owner = _dotted_name(node.func.value) or ""
                    if owner.endswith("event_logging") and node.func.attr not in {"emit", "load"}:
                        findings.append(f"{path}:{node.lineno}: event-specific destination")
        self.assertEqual(findings, [])

    def test_emission_is_typed_and_dynamic_sites_are_narrow(self) -> None:
        untyped: list[tuple[Path, int]] = []
        old_retry_code: list[tuple[Path, int]] = []
        ambiguous_retry_code = "analysis_retry_" + "stopped"
        registered_names = {
            event_type.__name__ for event_type in events.PROVIDER_EVENT_TYPES
        }
        for path in _production_paths():
            if path in {_EVENTS_PATH, _LOGGING_PATH}:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            functions = {
                node.name: node
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            parents = {
                child: parent
                for parent in ast.walk(tree)
                for child in ast.iter_child_nodes(parent)
            }
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and node.value == ambiguous_retry_code
                ):
                    old_retry_code.append((path, node.lineno))
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "emit"
                    and len(node.args) == 1
                ):
                    continue
                argument = node.args[0]
                function = next(
                    (
                        parent
                        for parent in _ancestors(node, parents)
                        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef))
                    ),
                    None,
                )
                if function is None or not _has_event_origin(
                    argument,
                    function,
                    functions,
                    registered_names,
                ):
                    untyped.append((path, node.lineno))
        self.assertEqual(untyped, [])
        self.assertEqual(old_retry_code, [])


def _ancestors(
    node: ast.AST,
    parents: dict[ast.AST, ast.AST],
) -> tuple[ast.AST, ...]:
    ancestors: list[ast.AST] = []
    while node in parents:
        node = parents[node]
        ancestors.append(node)
    return tuple(ancestors)


def _has_event_origin(
    expression: ast.expr,
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    registered_names: set[str],
) -> bool:
    if isinstance(expression, ast.Call):
        called = _dotted_name(expression.func)
        if called is None:
            return False
        if called.rsplit(".", 1)[-1] in registered_names:
            return True
        helper = functions.get(called)
        return helper is not None and _is_event_annotation(
            helper.returns,
            registered_names,
        )
    if not isinstance(expression, ast.Name):
        return False
    for parameter in (*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs):
        if parameter.arg == expression.id:
            return _is_event_annotation(parameter.annotation, registered_names)
    assignments = [
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == expression.id
            for target in node.targets
        )
    ]
    return bool(assignments) and all(
        _has_event_origin(value, function, functions, registered_names)
        for value in assignments
    )


def _is_event_annotation(
    annotation: ast.expr | None,
    registered_names: set[str],
) -> bool:
    name = None if annotation is None else _dotted_name(annotation)
    return name is not None and name.rsplit(".", 1)[-1] in {
        "ProviderEvent",
        *registered_names,
    }


if __name__ == "__main__":
    unittest.main()
