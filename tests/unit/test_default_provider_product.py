from __future__ import annotations

import subprocess
import unittest

from magnet_provider.provider_product import provider_contract_inventory
from magnet_provider_products.default import PRODUCT


class DefaultProviderProductTests(unittest.TestCase):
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
