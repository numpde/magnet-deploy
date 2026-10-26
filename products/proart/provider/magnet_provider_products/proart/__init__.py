"""Publish all three existing capabilities in one provider hello snapshot."""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider.process_config_v1_6 import decode_provider_policy_v1_6
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as _e01_binding
from magnet_provider_bindings.e_02_ch_nmrexp import (
    binding as _combined_nmr_binding,
)

from magnet_provider_bindings.g_01_nmr_forward import binding as _g01_binding


PRODUCT = ProviderProduct(
    product_id="proart",
    implementations=(
        _e01_binding.E01_IMPLEMENTATION,
        _combined_nmr_binding.IMPLEMENTATION,
        _g01_binding.IMPLEMENTATION,
    ),
    decode_policy=decode_provider_policy_v1_6,
)
