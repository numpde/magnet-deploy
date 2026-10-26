"""Prove installed ProArt membership and one complete native hello snapshot."""

from __future__ import annotations

from provider_policy_fixture import runtime_policy_for_example

from pathlib import Path
import subprocess
import sys
import textwrap
import tomllib
import unittest
from unittest.mock import patch

from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_IMPLEMENTATION
from magnet_provider_bindings.e_02_ch_nmrexp.binding import (
    IMPLEMENTATION as COMBINED_NMR_IMPLEMENTATION,
)
from magnet_provider_bindings.g_01_nmr_forward.binding import (
    IMPLEMENTATION as G01_IMPLEMENTATION,
)
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.provider_process import _prepare_configured_provider_hello
from magnet_provider_products.proart import PRODUCT


_EXPECTED_INVENTORY = (
    b'{"implementations":[{"implementation_ref":"e01",'
    b'"runner_contract_id":"magnet.e01.runner.v4",'
    b'"runner_ref":"e_01_jvae_nmrexp"},{"implementation_ref":"e02",'
    b'"runner_contract_id":"magnet.e02.runner.v3",'
    b'"runner_ref":"e_02_ch_nmrexp"},{"implementation_ref":"g01",'
    b'"runner_contract_id":"magnet.g01.runner.v1",'
    b'"runner_ref":"g_01_nmr_forward"}],"product_id":"proart"}'
)
_POLICY = Path("/reviewed-root/products/proart/provider.toml.example").read_bytes()
_DEPLOYMENT = Path(
    "/reviewed-root/products/proart/provider-deployment.toml"
)


class ProArtProviderProductTests(unittest.TestCase):
    def test_product_selects_each_implementation_authority_by_identity(
        self,
    ) -> None:
        self.assertEqual(len(PRODUCT.implementations), 3)
        self.assertIs(PRODUCT.implementations[0], E01_IMPLEMENTATION)
        self.assertIs(
            PRODUCT.implementations[1],
            COMBINED_NMR_IMPLEMENTATION,
        )
        self.assertIs(PRODUCT.implementations[2], G01_IMPLEMENTATION)

    def test_runtime_membership_matches_deployment_membership(self) -> None:
        deployment = tomllib.loads(_DEPLOYMENT.read_text())
        deployed_refs = {
            tomllib.loads(
                (Path("/reviewed-root") / manifest).read_text()
            )["implementation_ref"]
            for manifest in deployment["implementation_manifests"]
        }
        runtime_refs = {
            implementation.identity.implementation_ref
            for implementation in PRODUCT.implementations
        }

        self.assertEqual(runtime_refs, {"e01", "e02", "g01"})
        self.assertEqual(runtime_refs, deployed_refs)

    def test_configuration_is_resource_free(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            side_effect=AssertionError("configuration read binding document"),
        ):
            configured = PRODUCT.configure(runtime_policy_for_example(_POLICY))

        self.assertEqual(
            configured.config_schema_id, "magnet.provider.process.config.v1-6"
        )
        self.assertEqual(configured.product_id, "proart")

    def test_importing_the_product_acquires_no_resources(self) -> None:
        script = textwrap.dedent(
            """
            from pathlib import Path
            from unittest.mock import patch

            with (
                patch.object(
                    Path,
                    "open",
                    side_effect=AssertionError("import opened a local document"),
                ),
                patch.object(
                    Path,
                    "read_bytes",
                    side_effect=AssertionError("import read local document bytes"),
                ),
                patch.object(
                    Path,
                    "read_text",
                    side_effect=AssertionError("import read local document text"),
                ),
                patch(
                    "magnet_provider.analysis_implementation.read_bounded_regular_file",
                    side_effect=AssertionError("import read a local document"),
                ),
                patch(
                    "magnet_provider.openai_chat_interpreter."
                    "load_openai_chat_endpoint_specs",
                    side_effect=AssertionError("import loaded endpoint specs"),
                ),
                patch(
                    "magnet_provider.openai_chat_generation_runtime."
                    "OpenAIChatGenerationRuntime",
                    side_effect=AssertionError("import constructed a runtime"),
                ),
                patch(
                    "magnet_provider.single_runner_boot_owner."
                    "ThreadPoolExecutor",
                    side_effect=AssertionError("import acquired an executor"),
                ),
            ):
                from magnet_provider_products.proart import PRODUCT
            """
        )
        result = subprocess.run(
            [sys.executable, "-P", "-c", script],
            check=False,
            capture_output=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))

    def test_installed_command_reports_the_selected_contracts(self) -> None:
        result = subprocess.run(
            [sys.executable, "-P", "-c", textwrap.dedent("""
                import sys
                from importlib.metadata import distribution

                entrypoint, = (entry for entry in
                    distribution("magnet-provider-product-proart").entry_points
                    if entry.group == "console_scripts"
                    and entry.name == "magnet-provider-product")
                sys.argv = ["magnet-provider-product", "contract-inventory"]
                raise SystemExit(entrypoint.load()())
            """)],
            check=False,
            capture_output=True,
        )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(
            result.stdout,
            _EXPECTED_INVENTORY + b"\n",
        )

    def test_one_native_hello_contains_all_configured_offerings(self) -> None:
        """Build one complete snapshot from installed binding descriptions.

        This proves local preparation, not API acceptance or model execution.
        """
        configured = PRODUCT.configure(runtime_policy_for_example(_POLICY))
        self.assertEqual(
            tuple(lane.implementation for lane in configured.lanes),
            PRODUCT.implementations,
        )
        hello = _prepare_configured_provider_hello(
            configured, configured.signing_identity.provider_ref
        )
        document = parse_canonical_json_bytes(hello.canonical_body)
        self.assertEqual(hello.provider_ref, "provider:fixture")
        offerings = document["analysis_offerings"]
        self.assertEqual(
            [offering["analysis_kind_ref"] for offering in offerings],
            ["mol_from_1h_peaks", "mol_from_1h_13c_formula", "peaks_from_mol"],
        )
        self.assertEqual(
            [offering["description"] for offering in offerings],
            [lane.implementation.hello_description_path.read_text()
             for lane in configured.lanes],
        )

    def test_missing_or_foreign_lane_is_rejected(self) -> None:
        missing = _POLICY.split(b"[implementations.g01]", 1)[0]
        foreign = _POLICY.replace(b"implementations.g01", b"implementations.foreign")
        for name, policy in (("missing", missing), ("foreign", foreign)):
            with self.subTest(lane=name):
                with self.assertRaises(ValueError):
                    PRODUCT.configure(runtime_policy_for_example(policy))

    def test_cpu_example_has_exact_membership_without_devices(self) -> None:
        targets = tomllib.loads(Path(
            "/reviewed-root/products/proart/deployment.toml.example"
        ).read_text())
        self.assertEqual(targets["schema_id"], "magnet.provider.deployment.targets.v1")
        self.assertEqual(targets["product_id"], "proart")
        self.assertEqual(targets["implementations"], {
            ref: {"target": "cpu-x86_64"} for ref in ("e01", "e02", "g01")
        })


if __name__ == "__main__":
    unittest.main()
