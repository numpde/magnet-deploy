"""Publish all three scientific offerings through one SDK service."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp import application as e01
from magnet_provider_bindings.e_02_ch_nmrexp import application as e02
from magnet_provider_bindings.g_01_nmr_forward import application as g01

PRODUCT = ProviderProduct(product_id="proart", implementations=(e01, e02, g01))
