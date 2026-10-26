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
from magnet_provider_products.default import PRODUCT


_EXPECTED_INVENTORY = (
    b'{"implementations":[{"implementation_ref":"e01",'
    b'"runner_contract_id":"magnet.e01.runner.v4",'
    b'"runner_ref":"e_01_jvae_nmrexp"},{"implementation_ref":"e02",'
    b'"runner_contract_id":"magnet.e02.runner.v3",'
    b'"runner_ref":"e_02_ch_nmrexp"}],"product_id":"default"}'
)
_POLICY = Path("/reviewed-root/config/provider.toml.example").read_bytes()
_DEPLOYMENT = Path(
    "/reviewed-root/products/default/provider-deployment.toml"
)


class DefaultProviderProductTests(unittest.TestCase):
    def test_product_selects_each_implementation_authority_by_identity(
        self,
    ) -> None:
        self.assertEqual(len(PRODUCT.implementations), 2)
        self.assertIs(PRODUCT.implementations[0], E01_IMPLEMENTATION)
        self.assertIs(
            PRODUCT.implementations[1],
            COMBINED_NMR_IMPLEMENTATION,
        )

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
        self.assertEqual(configured.product_id, "default")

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
                from magnet_provider_products.default import PRODUCT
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
            ["magnet-provider-product", "contract-inventory"],
            check=False,
            capture_output=True,
        )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(
            result.stdout,
            _EXPECTED_INVENTORY + b"\n",
        )


if __name__ == "__main__":
    unittest.main()
