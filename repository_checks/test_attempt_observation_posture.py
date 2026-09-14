"""Keep Attempt snapshot reading and lifecycle interpretation in closed campaigns."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import magnet_provider
import magnet_provider_products.default as default_product


_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_REVIEWED_ROOT = Path("/reviewed-root")
_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SOURCE_ROOT = _REVIEWED_ROOT if _REVIEWED_ROOT.is_dir() else _REPOSITORY_ROOT
_PRODUCT_ROOT = (
    Path(default_product.__file__).resolve().parent
    if default_product.__file__ is not None
    else _SOURCE_ROOT
    / "products/default/provider/magnet_provider_products/default"
)
_MODEL_RUNTIME_ROOTS = tuple(
    sorted(
        (_SOURCE_ROOT / "models").glob(
            "*/provider/magnet_provider_bindings"
        )
    )
)
_CLOSED_CAMPAIGN_OWNERS = {
    "terminal_reconciliation.py",
    "journal_archive.py",
    "attempt_observation.py",
    "provider_attempt_recovery.py",
}
_ALLOWED_OBSERVATION_DEPENDENCIES = {
    "magnet_provider.attempt_read",
    "magnet_provider.provider_protocol",
}


class AttemptObservationPostureTests(unittest.TestCase):
    def test_controller_owns_attempt_observation_campaigns(self) -> None:
        owners = _call_owners("begin_attempt_observation")
        self.assertEqual(owners, {"controller.py"})

    def test_attempt_snapshot_readers_are_closed_campaign_owners(self) -> None:
        self.assertEqual(
            _call_owners("read_execution_attempt"),
            _CLOSED_CAMPAIGN_OWNERS,
        )

    def test_observation_campaign_is_dependency_light(self) -> None:
        imported = {
            dependency
            for dependency in _imported_modules(
                _parse(_PROVIDER_ROOT / "attempt_observation.py")
            )
            if dependency.startswith("magnet_provider.")
        }
        self.assertEqual(imported, _ALLOWED_OBSERVATION_DEPENDENCIES)


def _call_owners(operation: str) -> set[str]:
    return {
        _source_label(source)
        for source in _runtime_sources()
        if any(
            isinstance(node, ast.Call)
            and (
                isinstance(node.func, ast.Name) and node.func.id == operation
                or isinstance(node.func, ast.Attribute)
                and node.func.attr == operation
            )
            for node in ast.walk(_parse(source))
        )
    }


def _runtime_sources() -> tuple[Path, ...]:
    if not _MODEL_RUNTIME_ROOTS:
        raise AssertionError("provider model runtime source inventory is empty")
    sources = [*_PROVIDER_ROOT.glob("*.py"), *_PRODUCT_ROOT.glob("*.py")]
    for root in _MODEL_RUNTIME_ROOTS:
        sources.extend(root.glob("**/*.py"))
    return tuple(sorted(sources))


def _source_label(source: Path) -> str:
    if source.parent in {_PROVIDER_ROOT, _PRODUCT_ROOT}:
        return source.name
    return str(source.relative_to(_SOURCE_ROOT))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> set[str]:
    return {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }


if __name__ == "__main__":
    unittest.main()
