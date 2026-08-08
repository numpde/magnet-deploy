from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch

from magnet_provider.provider_product import provider_contract_inventory
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_IMPLEMENTATION
from magnet_provider_products.default import PRODUCT


_EXPECTED_INVENTORY = (
    b'{"implementations":[{"implementation_ref":"e01",'
    b'"runner_contract_id":"magnet.e01.runner.v2",'
    b'"runner_ref":"e_01_jvae_nmrexp"}],"product_id":"default"}'
)
_POLICY = Path("/reviewed-root/config/provider.toml.example").read_bytes()


class DefaultProviderProductTests(unittest.TestCase):
    def test_product_selects_the_e01_authority_by_identity(self) -> None:
        self.assertEqual(PRODUCT.implementations, (E01_IMPLEMENTATION,))
        self.assertIs(PRODUCT.implementations[0], E01_IMPLEMENTATION)

    def test_configuration_is_resource_free(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            side_effect=AssertionError("configuration read binding document"),
        ):
            configured = PRODUCT.configure(_POLICY)

        self.assertEqual(
            configured.config_schema_id, "magnet.provider.process.config.v1-3"
        )
        self.assertEqual(configured.product_id, "default")
        self.assertIs(configured.lanes[0].implementation, E01_IMPLEMENTATION)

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
                    "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner."
                    "E01Runtime",
                    side_effect=AssertionError("import constructed a runtime"),
                ),
                patch(
                    "magnet_provider.single_runner_boot_owner."
                    "ThreadPoolExecutor",
                    side_effect=AssertionError("import acquired an executor"),
                ),
            ):
                from magnet_provider_products.default import PRODUCT
                from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
                    E01_IMPLEMENTATION,
                )

            assert PRODUCT.implementations[0] is E01_IMPLEMENTATION
            """
        )
        result = subprocess.run(
            [sys.executable, "-P", "-c", script],
            check=False,
            capture_output=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))

    def test_contract_inventory_bytes_remain_stable(self) -> None:
        self.assertEqual(provider_contract_inventory(PRODUCT), _EXPECTED_INVENTORY)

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
