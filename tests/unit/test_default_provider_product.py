from __future__ import annotations

import unittest

from magnet_provider.provider_product import ProviderProduct
from magnet_provider.startup_documents import parse_provider_process_config
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default import PRODUCT


class DefaultProviderProductTests(unittest.TestCase):
    def test_selects_the_exact_e01_capability(self) -> None:
        self.assertIs(type(PRODUCT), ProviderProduct)
        self.assertEqual(PRODUCT.capabilities, (E01_CAPABILITY,))
        self.assertIs(PRODUCT.capabilities[0], E01_CAPABILITY)
        self.assertIs(PRODUCT.decode_config, parse_provider_process_config)


if __name__ == "__main__":
    unittest.main()
