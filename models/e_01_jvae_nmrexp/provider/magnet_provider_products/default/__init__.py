"""The deployed provider product."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY
from magnet_provider_products.default.config_v1 import decode_config_v1


PRODUCT = ProviderProduct(
    product_id="default",
    capabilities=(E01_CAPABILITY,),
    decode_config=decode_config_v1,
)
