"""Keep the runnerless test contribution isolated from production selection."""

from __future__ import annotations

import ast
from pathlib import Path
import tomllib
import unittest


_REVIEWED_ROOT = Path("/reviewed-root")
_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SOURCE_ROOT = _REVIEWED_ROOT if _REVIEWED_ROOT.is_dir() else _REPOSITORY_ROOT
_FIXTURE_ROOT = _SOURCE_ROOT / "models/embedded_fixture"
_PACKAGE_ROOT = (
    _FIXTURE_ROOT
    / "provider/magnet_provider_bindings/embedded_fixture"
)
_FORBIDDEN_DEPENDENCY_ROOTS = {
    "magnet_provider.owner_session_endpoint",
    "magnet_provider.runner_session",
    "magnet_provider.single_runner_boot_owner",
    "magnet_runner_contracts",
    "magnet_provider_bindings.e_01_jvae_nmrexp",
}


class EmbeddedFixtureContributionPostureTests(unittest.TestCase):
    def test_runnerless_fixture_has_no_runner_or_private_provider_dependencies(
        self,
    ) -> None:
        imported = {
            dependency
            for source in _PACKAGE_ROOT.rglob("*.py")
            for dependency in _imported_names(
                ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
            )
        }
        for dependency in imported:
            with self.subTest(dependency=dependency):
                components = dependency.split(".")
                self.assertFalse(
                    components[0] == "magnet_provider"
                    and any(part.startswith("_") for part in components[1:])
                )
                self.assertFalse(
                    any(
                        dependency == forbidden
                        or dependency.startswith(f"{forbidden}.")
                        for forbidden in _FORBIDDEN_DEPENDENCY_ROOTS
                    )
                )

    def test_runnerless_fixture_is_absent_from_the_default_product(self) -> None:
        from magnet_provider_products.default import PRODUCT

        self.assertNotIn(
            "embedded_fixture",
            {
                implementation.identity.implementation_ref
                for implementation in PRODUCT.implementations
            },
        )
        deployment = tomllib.loads(
            (
                _SOURCE_ROOT / "products/default/provider-deployment.toml"
            ).read_text(encoding="utf-8")
        )
        self.assertNotIn(
            "models/embedded_fixture/provider/deployment.toml",
            deployment["implementation_manifests"],
        )


def _imported_names(tree: ast.Module) -> set[str]:
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.add(module)
            imported.update(f"{module}.{alias.name}" for alias in node.names)
    return imported


if __name__ == "__main__":
    unittest.main()
