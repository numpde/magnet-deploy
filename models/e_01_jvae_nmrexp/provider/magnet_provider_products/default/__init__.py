"""The deployed provider product."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY


PRODUCT = ProviderProduct(capabilities=(E01_CAPABILITY,))
