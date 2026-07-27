from __future__ import annotations

import unittest

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default import PRODUCT
from magnet_provider_products.default.config_v1 import decode_config_v1


class DefaultProviderProductTests(unittest.TestCase):
    def test_selects_the_exact_e01_capability(self) -> None:
        self.assertIs(type(PRODUCT), ProviderProduct)
        self.assertEqual(PRODUCT.product_id, "default")
        self.assertEqual(PRODUCT.capabilities, (E01_CAPABILITY,))
        self.assertIs(PRODUCT.capabilities[0], E01_CAPABILITY)
        self.assertIs(getattr(PRODUCT.decode_config, "func"), decode_config_v1)


if __name__ == "__main__":
    unittest.main()
