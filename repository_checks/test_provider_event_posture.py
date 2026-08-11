"""Keep typed provider-event identity and scalar projection single-source."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider.provider_events as events
import magnet_provider_products.default as default_product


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

    def test_catalogue_is_dependency_light(self) -> None:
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

    def test_renderer_is_generic_over_the_closed_catalogue(self) -> None:
        tree = ast.parse(_EVENTS_PATH.read_text(encoding="utf-8"))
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
                    if (
                        "provider_event=" in node.value
                        or "interpreter_event=" in node.value
                    ):
                        findings.append(f"{path}:{node.lineno}: rendered event identity")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    owner = _dotted_name(node.func.value) or ""
                    if owner.endswith("event_logging") and node.func.attr not in {"emit", "load"}:
                        findings.append(f"{path}:{node.lineno}: event-specific destination")
        self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
