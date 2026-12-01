"""Select the forward predictor for local SDK qualification."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.g_01_nmr_forward import application as g01

PRODUCT = ProviderProduct(product_id="g01_local", implementations=(g01,))
