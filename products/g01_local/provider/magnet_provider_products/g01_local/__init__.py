"""Select G01's prepared forward offering for a local provider.

The generic process/policy boundary follows products/default/provider. The
binding uses the proposed API catalog contract; building this package does not
install a catalog row, grant project access or activate a deployment.
"""

from magnet_provider.provider_product import ProviderProduct
from magnet_provider.process_config_v1_6 import decode_provider_policy_v1_6
from magnet_provider_bindings.g_01_nmr_forward.binding import IMPLEMENTATION


PRODUCT = ProviderProduct(
    product_id="g01_local",
    implementations=(IMPLEMENTATION,),
    decode_policy=decode_provider_policy_v1_6,
)
