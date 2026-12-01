"""Publish the two molecular-generation offerings through the SDK service."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp import application as e01
from magnet_provider_bindings.e_02_ch_nmrexp import application as e02

PRODUCT = ProviderProduct(product_id="default", implementations=(e01, e02))
