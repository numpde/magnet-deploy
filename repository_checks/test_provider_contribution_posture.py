"""Prove the embedded runnerless contribution's complete repository boundary."""

from __future__ import annotations

import ast
from pathlib import Path
import tomllib
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
_PACKAGE_ROOT = (
    REVIEWED_ROOT
    / "models/embedded_fixture/provider/magnet_provider_bindings/embedded_fixture"
)


class EmbeddedFixtureContributionPostureTests(unittest.TestCase):
    def test_embedded_fixture_python_authorities_have_one_owner(self) -> None:
        from magnet_provider_bindings.embedded_fixture.binding import (
            EMBEDDED_FIXTURE_IMPLEMENTATION,
        )

        assignments: dict[str, list[Path]] = {
            "IMPLEMENTATION_REF": [],
            "ANALYSIS_KIND_REF": [],
            "EMBEDDED_FIXTURE_IMPLEMENTATION": [],
        }
        failure_kind_owners: list[Path] = []
        trees: dict[str, ast.Module] = {}
        for source in _PACKAGE_ROOT.glob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"), source)
            trees[source.name] = tree
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and (
                    node.name == "EmbeddedFixtureFailureKind"
                ):
                    failure_kind_owners.append(source)
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = (
                        node.targets if isinstance(node, ast.Assign) else [node.target]
                    )
                    for target in targets:
                        if isinstance(target, ast.Name) and target.id in assignments:
                            assignments[target.id].append(source)

        identity = _PACKAGE_ROOT / "identity.py"
        policy = _PACKAGE_ROOT / "analysis_failure_policy.py"
        binding = _PACKAGE_ROOT / "binding.py"
        self.assertEqual(assignments["IMPLEMENTATION_REF"], [identity])
        self.assertEqual(assignments["ANALYSIS_KIND_REF"], [identity])
        self.assertEqual(assignments["EMBEDDED_FIXTURE_IMPLEMENTATION"], [binding])
        self.assertEqual(failure_kind_owners, [policy])
        self.assertEqual(
            EMBEDDED_FIXTURE_IMPLEMENTATION.identity.implementation_ref,
            "embedded_fixture",
        )
        self.assertIsNone(EMBEDDED_FIXTURE_IMPLEMENTATION.runner_requirement)

        binding_imports = _imported_names(trees["binding.py"])
        self.assertNotIn("tomllib", binding_imports)
        self.assertNotIn("magnet_provider.controller.AnalysisFailed", binding_imports)
        self.assertNotIn(
            "magnet_provider.controller.AnalysisFailureRule", binding_imports
        )
        binding_names = {
            node.id
            for node in ast.walk(trees["binding.py"])
            if isinstance(node, ast.Name)
        }
        self.assertTrue(
            {"tomllib", "AnalysisFailed", "AnalysisFailureRule"}.isdisjoint(
                binding_names
            )
        )
        processor_imports = _imported_names(trees["processor.py"])
        self.assertIn(
            "magnet_provider_bindings.embedded_fixture.identity.ANALYSIS_KIND_REF",
            processor_imports,
        )
        self.assertIn(
            "magnet_provider_bindings.embedded_fixture.analysis_failure_policy."
            "EmbeddedFixtureFailureKind",
            processor_imports,
        )

    def test_embedded_fixture_package_dependencies_are_minimal(self) -> None:
        root = REVIEWED_ROOT / "models/embedded_fixture"
        metadata = tomllib.loads(
            (root / "pyproject.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            metadata["project"]["name"],
            "magnet-provider-binding-embedded-fixture",
        )
        self.assertEqual(
            metadata["project"]["dependencies"],
            ["magnet-provider-core==0.1.0"],
        )
        self.assertEqual(
            metadata["tool"]["setuptools"]["packages"]["find"],
            {
                "where": ["provider"],
                "include": ["magnet_provider_bindings.embedded_fixture"],
                "namespaces": True,
            },
        )
        self.assertEqual(
            metadata["tool"]["setuptools"]["package-data"],
            {
                "magnet_provider_bindings.embedded_fixture": [
                    "about/*.md",
                    "analysis_failure_policy.toml",
                ]
            },
        )

        imported_names = {
            imported
            for source in _PACKAGE_ROOT.rglob("*.py")
            for imported in _imported_names(
                ast.parse(source.read_text(encoding="utf-8"), source)
            )
        }
        forbidden_roots = (
            "httpx",
            "socket",
            "magnet_provider.runner_session",
            "magnet_provider.single_runner_boot_owner",
            "magnet_runner_contracts",
            "magnet_provider_bindings.e_01_jvae_nmrexp",
        )
        for imported in imported_names:
            with self.subTest(imported=imported):
                components = imported.split(".")
                self.assertFalse(
                    components[0] == "magnet_provider"
                    and any(
                        component.startswith("_")
                        for component in components[1:]
                    ),
                    f"private generic provider dependency: {imported}",
                )
                self.assertFalse(
                    any(
                        imported == forbidden
                        or imported.startswith(f"{forbidden}.")
                        for forbidden in forbidden_roots
                    ),
                    f"forbidden fixture dependency: {imported}",
                )

    def test_embedded_fixture_host_manifest_and_compose_are_runnerless(
        self,
    ) -> None:
        root = REVIEWED_ROOT / "models/embedded_fixture"
        manifest = tomllib.loads(
            (root / "provider/deployment.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest, {"implementation_ref": "embedded_fixture"})
        compose = (root / "provider/provider.compose.yml").read_text(
            encoding="utf-8"
        )
        for forbidden in (
            "depends_on",
            "runner-embedded_fixture",
            "runner-session-embedded_fixture",
        ):
            self.assertNotIn(forbidden, compose)

    def test_embedded_fixture_is_absent_from_the_default_product(self) -> None:
        from magnet_provider_products.default import PRODUCT

        self.assertNotIn(
            "embedded_fixture",
            {
                item.identity.implementation_ref
                for item in PRODUCT.implementations
            },
        )
        default_host = tomllib.loads(
            (
                REVIEWED_ROOT / "products/default/provider-deployment.toml"
            ).read_text(encoding="utf-8")
        )
        self.assertNotIn(
            "models/embedded_fixture/provider/deployment.toml",
            default_host["implementation_manifests"],
        )

    def test_embedded_fixture_inventory_is_implementation_only(self) -> None:
        from magnet_provider.provider_product import (
            ProviderProduct,
            provider_contract_inventory,
        )
        from magnet_provider_bindings.embedded_fixture.binding import (
            EMBEDDED_FIXTURE_IMPLEMENTATION,
        )
        from magnet_provider_products.default import PRODUCT

        runnerless_product = ProviderProduct(
            product_id="runnerless_fixture",
            implementations=(EMBEDDED_FIXTURE_IMPLEMENTATION,),
            decode_policy=PRODUCT.decode_policy,
        )
        self.assertEqual(
            provider_contract_inventory(runnerless_product),
            b'{"implementations":[{"implementation_ref":"embedded_fixture"}],'
            b'"product_id":"runnerless_fixture"}',
        )

    def test_fixture_product_declarations_select_expected_implementations(
        self,
    ) -> None:
        fixture_root = Path(
            "/test-suites/repository/fixtures/provider-products"
        )
        runnerless = tomllib.loads(
            (fixture_root / "runnerless.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            runnerless,
            {
                "product_id": "runnerless_fixture",
                "implementation_manifests": [
                    "models/embedded_fixture/provider/deployment.toml"
                ],
            },
        )
        mixed = tomllib.loads(
            (fixture_root / "mixed.toml").read_text(encoding="utf-8")
        )
        self.assertEqual(
            mixed,
            {
                "product_id": "default",
                "implementation_manifests": [
                    "models/e_01_jvae_nmrexp/provider/deployment.toml",
                    "models/embedded_fixture/provider/deployment.toml",
                ],
            },
        )

    def test_obsolete_synthetic_embedded_files_are_absent(self) -> None:
        fixture_root = Path(
            "/test-suites/repository/fixtures/image-build-inputs"
        )
        self.assertFalse((fixture_root / "binding-config-embedded.toml").exists())
        self.assertFalse(
            (fixture_root / "implementation-deployment-embedded.toml").exists()
        )
        provider_products = Path(
            "/test-suites/repository/fixtures/provider-products"
        )
        self.assertEqual(
            {path.name for path in provider_products.iterdir()},
            {"mixed.toml", "runnerless.toml"},
        )
        self.assertFalse(
            (fixture_root / "provider-deployment-mixed.toml").exists()
        )
        self.assertFalse(
            (fixture_root / "provider-deployment-runnerless.toml").exists()
        )

    def test_test_image_stages_the_declared_runnerless_product(self) -> None:
        dockerfile = (
            REVIEWED_ROOT / "containers/test/Dockerfile"
        ).read_text(encoding="utf-8")
        obsolete_direct_install = "set -- . models/" + "embedded_fixture"
        self.assertNotIn(obsolete_direct_install, dockerfile)
        self.assertNotIn("embedded_fixture", dockerfile)
        for required in (
            "repository_checks/fixtures/provider-products/runnerless.toml",
            "test-products/runnerless.toml implementation_manifests",
            'inputs="$project/provider/image-inputs.txt"',
            'cp -p "$manifest" "$stage/$manifest"',
            'test ! -L "$manifest"',
            'test ! -L "$inputs"',
            'LC_ALL=C sort -C -u -- "$inputs"',
            'done < "$inputs"',
            'test -f "$stage/$project/pyproject.toml"',
            'set -- "$@" "$stage/$project"',
        ):
            with self.subTest(required=required):
                self.assertIn(required, dockerfile)

        remove_original = dockerfile.index('rm -rf "$project"')
        leave_build_tree = dockerfile.index("&& cd /tmp")
        install = dockerfile.index("&& python -m pip install")
        remove_staging = dockerfile.index('&& rm -rf /build "$stage"')
        self.assertLess(remove_original, leave_build_tree)
        self.assertLess(leave_build_tree, install)
        self.assertLess(install, remove_staging)


def _imported_names(tree: ast.Module) -> set[str]:
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_names.update(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported_names.add(module)
            imported_names.update(
                f"{module}.{alias.name}" for alias in node.names
            )
    return imported_names


if __name__ == "__main__":
    unittest.main()
