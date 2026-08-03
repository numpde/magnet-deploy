"""Keep Server A adapters and Job-feed parsing independent of the controller."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
import magnet_provider.controller as controller
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_PROTOCOL_NAMES = frozenset(
    {
        "ProviderProtocolContractError",
        "ProviderProtocolFailureReason",
        "ExecutionAttemptCommitCertainty",
        "ProviderProtocolFailure",
        "ProviderJobNotFound",
        "JobInputReadUnavailable",
        "ExecutionAttemptUnavailable",
        "ExecutionAttemptNotFound",
        "ExecutionAttemptReadUnavailable",
        "ExecutionAttemptConflict",
        "ProviderProtocolClient",
        "TerminalDeliveryOutcome",
    }
)
_MOVED_NAMES = _PROTOCOL_NAMES | {"SelectedJob"}
_ALLOWED_PROTOCOL_DEPENDENCIES = frozenset(
    {
        "magnet_provider.attempt_outcome",
        "magnet_provider.attempt_progress",
        "magnet_provider.attempt_start",
    }
)


class ProviderProtocolPostureTests(unittest.TestCase):
    def test_moved_values_have_one_declaration_owner(self) -> None:
        declarations = {name: [] for name in _MOVED_NAMES}
        for source in _production_sources():
            for node in _parse(source).body:
                name = _declaration_name(node)
                if name in declarations:
                    declarations[name].append(
                        source.name
                        if source.parent in {_PROVIDER_ROOT, _PRODUCT_ROOT}
                        else str(source.relative_to(_REVIEWED_ROOT))
                    )

        self.assertEqual(
            declarations,
            {
                **{
                    name: ["provider_protocol.py"]
                    for name in _PROTOCOL_NAMES
                },
                "SelectedJob": ["job_feed.py"],
            },
        )

    def test_controller_consumes_private_protocol_and_feed_modules(self) -> None:
        tree = _parse(_PROVIDER_ROOT / "controller.py")
        imports = {
            alias.name: alias.asname
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertEqual(
            {
                name: imports.get(name)
                for name in (
                    "magnet_provider.provider_protocol",
                    "magnet_provider.job_feed",
                )
            },
            {
                "magnet_provider.provider_protocol": "_provider_protocol",
                "magnet_provider.job_feed": "_job_feed",
            },
        )
        self.assertFalse(
            any(
                isinstance(node, ast.ImportFrom)
                and node.module
                in {
                    "magnet_provider.provider_protocol",
                    "magnet_provider.job_feed",
                }
                for node in tree.body
            )
        )
        for name in _MOVED_NAMES:
            with self.subTest(name=name):
                self.assertFalse(hasattr(controller, name))

    def test_adapters_and_feed_do_not_import_controller(self) -> None:
        for name in ("provider_http.py", "job_feed.py"):
            with self.subTest(name=name):
                self.assertNotIn(
                    "magnet_provider.controller",
                    _imported_modules(_parse(_PROVIDER_ROOT / name)),
                )

    def test_production_and_tests_do_not_import_moved_controller_names(
        self,
    ) -> None:
        sources = (*_production_sources(), *Path("/test-suites").glob("**/*.py"))
        for source in sources:
            imported = {
                alias.name
                for node in ast.walk(_parse(source))
                if isinstance(node, ast.ImportFrom)
                and node.module == "magnet_provider.controller"
                for alias in node.names
            }
            with self.subTest(source=str(source)):
                self.assertEqual(imported & _MOVED_NAMES, set())

    def test_protocol_has_only_dependency_light_provider_imports(self) -> None:
        source = _PROVIDER_ROOT / "provider_protocol.py"
        imported = {
            module
            for module in _imported_modules(_parse(source))
            if module.startswith("magnet_provider.")
        }

        self.assertEqual(imported, _ALLOWED_PROTOCOL_DEPENDENCIES)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _production_sources() -> tuple[Path, ...]:
    return (
        *_PROVIDER_ROOT.glob("*.py"),
        *(_REVIEWED_ROOT / "models").glob("**/*.py"),
        *_PRODUCT_ROOT.glob("*.py"),
    )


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


def _imported_modules(tree: ast.AST) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    return imported
