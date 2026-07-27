"""The deployed provider product."""

from functools import partial

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default.config_v1 import decode_config_v1


DEFAULT_PRODUCT_ID = "default"
PRODUCT = ProviderProduct(
    product_id=DEFAULT_PRODUCT_ID,
    capabilities=(E01_CAPABILITY,),
    decode_config=partial(decode_config_v1, product_id=DEFAULT_PRODUCT_ID),
)
