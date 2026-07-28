from __future__ import annotations

import subprocess
import unittest

from magnet_provider.provider_product import (
    ProviderProduct,
    provider_contract_inventory,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default import DEFAULT_REGISTRATION, PRODUCT
from magnet_provider_products.default.config import decode_default_config


class DefaultProviderProductTests(unittest.TestCase):
    def test_selects_the_exact_e01_capability(self) -> None:
        self.assertIs(type(PRODUCT), ProviderProduct)
        self.assertEqual(PRODUCT.product_id, "default")
        self.assertEqual(PRODUCT.registrations, (DEFAULT_REGISTRATION,))
        self.assertIs(PRODUCT.registrations[0], DEFAULT_REGISTRATION)
        self.assertIs(PRODUCT.registrations[0].definition, E01_CAPABILITY)
        self.assertIs(PRODUCT.decode_document, decode_default_config)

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
            provider_contract_inventory(PRODUCT) + b"\n",
        )


if __name__ == "__main__":
    unittest.main()
