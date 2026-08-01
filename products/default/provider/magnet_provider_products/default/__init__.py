"""The deployed provider product."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_IMPLEMENTATION,
)
from magnet_provider_products.default.config import decode_default_config


PRODUCT = ProviderProduct(
    product_id="default",
    implementations=(E01_IMPLEMENTATION,),
    decode_document=decode_default_config,
)
