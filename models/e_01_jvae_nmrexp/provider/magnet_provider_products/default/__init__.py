"""The deployed provider product."""

from functools import partial
from pathlib import Path

from magnet_provider.capability_definition import prepare_document_capability_binding
from magnet_provider.capability_lane import CapabilityRegistration
from magnet_provider.local_input import LocalDocumentSpec
from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_CAPABILITY,
    prepare_e01_binding_document,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    MAXIMUM_DOCUMENT_BYTES,
)
from magnet_provider_products.default.config import decode_default_config


DEFAULT_PRODUCT_ID = "default"
# This path is static product/deployment wiring. Operator policy may
# parameterize E01, but it cannot redirect the selected binding document.
DEFAULT_REGISTRATION = CapabilityRegistration(
    E01_CAPABILITY,
    partial(
        prepare_document_capability_binding,
        LocalDocumentSpec(
            Path("/run/config/magnet-provider/capabilities/e01.toml"),
            MAXIMUM_DOCUMENT_BYTES,
        ),
        prepare_e01_binding_document,
    ),
)
PRODUCT = ProviderProduct(
    product_id=DEFAULT_PRODUCT_ID,
    registrations=(DEFAULT_REGISTRATION,),
    decode_document=decode_default_config,
)
