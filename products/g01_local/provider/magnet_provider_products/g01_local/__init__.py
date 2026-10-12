"""Select G01 for a local provider without claiming a public API kind.

The generic process/policy boundary follows products/default/provider. G01's
binding retains g01_local_runtime_fixture until the API catalog owner admits a
public forward-NMR kind; building this package does not activate a deployment.
"""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider.process_config_v1_5 import decode_provider_policy_v1_5
from magnet_provider_bindings.g_01_nmr_forward.binding import IMPLEMENTATION


PRODUCT = ProviderProduct(
    product_id="g01_local",
    implementations=(IMPLEMENTATION,),
    decode_policy=decode_provider_policy_v1_5,
)
