"""Keep one configured product as the process runtime authority."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_PROCESS_PATH = _PROVIDER_ROOT / "provider_process.py"
_PRODUCT_PATH = _PROVIDER_ROOT / "provider_product.py"


class ConfiguredProviderPostureTests(unittest.TestCase):
    def test_configured_provider_has_one_complete_runtime_shape(self) -> None:
        tree = _parse(_PRODUCT_PATH)
        declaration = _class(tree, "ConfiguredProvider")
        fields = tuple(
            node.target.id
            for node in declaration.body
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
        )
        self.assertEqual(
            fields,
            ("product_id", "config_schema_id", "shared", "lanes"),
        )

        declarations = []
        construction_sites = []
        for source in _production_sources():
            source_tree = _parse(source)
            for node in ast.walk(source_tree):
                if isinstance(node, ast.ClassDef) and node.name == "ConfiguredProvider":
                    declarations.append(source.name)
                if (
                    isinstance(node, ast.Call)
                    and (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "ConfiguredProvider"
                        or isinstance(node.func, ast.Attribute)
                        and node.func.attr == "ConfiguredProvider"
                    )
                ):
                    construction_sites.append(
                        (source.name, _enclosing_function(source_tree, node))
                    )
        self.assertEqual(declarations, ["provider_product.py"])
        self.assertEqual(construction_sites, [("provider_product.py", "configure")])

    def test_static_and_configured_products_share_inventory_validation(self) -> None:
        tree = _parse(_PRODUCT_PATH)
        calls = {
            class_name: {
                node.func.id
                for node in ast.walk(_method(_class(tree, class_name), "__post_init__"))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            for class_name in ("ConfiguredProvider", "ProviderProduct")
        }
        self.assertIn("_require_unique_implementation_facts", calls["ConfiguredProvider"])
        self.assertIn("_require_unique_implementation_facts", calls["ProviderProduct"])

    def test_process_uses_only_configured_product_facts_after_decoding(self) -> None:
        tree = _parse(_PROCESS_PATH)
        forbidden = {
            (node.value.id, node.attr)
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "product"
            and node.attr in {"implementations", "product_id"}
        }
        self.assertEqual(forbidden, set())
        hello = _function(tree, "_prepare_configured_provider_hello")
        self.assertEqual(
            _annotation_name(hello.args.args[0].annotation),
            "ConfiguredProvider",
        )
        publisher = _function(tree, "_publish_provider_hello")
        annotations = {
            _annotation_name(argument.annotation)
            for argument in (*publisher.args.args, *publisher.args.kwonlyargs)
        }
        self.assertFalse(annotations & {"ProviderProduct", "ProviderSharedPolicy"})

        for function_name in ("_run_provider", "_prepare_configured_provider_hello"):
            with self.subTest(function_name=function_name):
                self.assertTrue(
                    any(
                        isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name)
                        and node.value.id == "configured"
                        and node.attr == "lanes"
                        for node in ast.walk(_function(tree, function_name))
                    )
                )


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    core = tuple(_PROVIDER_ROOT.glob("*.py"))
    models = tuple((_REVIEWED_ROOT / "models").glob("**/*.py"))
    product = tuple(_PRODUCT_ROOT.glob("*.py"))
    if not core or not models or not product:
        raise AssertionError("production source inventory is incomplete")
    return (*core, *models, *product)


def _class(tree: ast.Module, name: str) -> ast.ClassDef:
    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one class {name}, found {len(matches)}")
    return matches[0]


def _method(declaration: ast.ClassDef, name: str) -> ast.FunctionDef:
    matches = [
        node
        for node in declaration.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one method {name}, found {len(matches)}")
    return matches[0]


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    matches = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    ]
    if len(matches) != 1:
        raise AssertionError(f"expected one function {name}, found {len(matches)}")
    return matches[0]


def _annotation_name(annotation: ast.expr | None) -> str | None:
    return annotation.id if isinstance(annotation, ast.Name) else None


def _enclosing_function(tree: ast.Module, target: ast.AST) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if target in ast.walk(node):
                return node.name
    return None
