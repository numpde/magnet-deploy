"""Keep provider event severity in the event-logging policy owner."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest
from unittest.mock import patch

import magnet_provider
from magnet_provider import provider_process
import magnet_provider_products.default as default_product


_REVIEWED_ROOT = Path("/reviewed-root")
_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SOURCE_ROOT = _REVIEWED_ROOT if _REVIEWED_ROOT.is_dir() else _REPOSITORY_ROOT
_PROVIDER_ROOT = Path(magnet_provider.__file__).resolve().parent
_PRODUCT_ROOT = Path(default_product.__file__).resolve().parent
_POLICY_PATH = _PROVIDER_ROOT / "provider_event_logging.py"
_PROCESS_PATH = _PROVIDER_ROOT / "provider_process.py"
_RUNNER_LIFECYCLE_PATH = _PROVIDER_ROOT / "owner_session_supervisor.py"
_SEVERITY_METHODS = {
    "critical",
    "debug",
    "error",
    "exception",
    "fatal",
    "info",
    "log",
    "warn",
    "warning",
}


class ProviderEventLoggingPostureTests(unittest.TestCase):
    def test_provider_logging_has_only_policy_and_process_owners(self) -> None:
        importers = {
            path
            for path in _provider_event_sources()
            if any(
                module == "logging" or module.startswith("logging.")
                for module in _imported_modules(_parse(path))
            )
        }
        self.assertEqual(
            importers,
            {_POLICY_PATH, _PROCESS_PATH},
        )

    def test_process_logging_configuration_does_not_emit_events(self) -> None:
        with patch.object(provider_process, "logging", autospec=True) as logging_backend:
            logging_backend.getLogger.return_value.handlers = []
            provider_process._configure_process_logging()
        severity_calls = {
            call[0].rsplit(".", 1)[-1]
            for call in logging_backend.mock_calls
            if call[0].rsplit(".", 1)[-1] in _SEVERITY_METHODS
        }
        self.assertEqual(severity_calls, set())


def _provider_event_sources() -> tuple[Path, ...]:
    sources = set(_PROVIDER_ROOT.rglob("*.py"))
    sources.update(_PRODUCT_ROOT.rglob("*.py"))
    sources.update(
        path
        for provider_root in (_SOURCE_ROOT / "models").glob("*/provider")
        for path in provider_root.rglob("*.py")
    )
    # The shared supervisor is a runner process-lifecycle owner, not a source
    # of provider-domain events. Its logging behavior has a focused unit owner.
    sources.remove(_RUNNER_LIFECYCLE_PATH)
    if not sources:
        raise AssertionError("provider source inventory is empty")
    return tuple(sorted(sources))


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
