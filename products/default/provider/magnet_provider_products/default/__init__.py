"""The deployed provider product."""

from functools import partial

from magnet_provider.analysis_implementation_definition import (
    ProductAnalysisImplementation,
    prepare_document_analysis_implementation,
)
from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_BINDING_DOCUMENT,
    E01_DEFINITION,
    prepare_e01_binding_document,
)
from magnet_provider_products.default.config import decode_default_config


DEFAULT_PRODUCT_ID = "default"
# The product selects E01; the binding owns its fixed local paths and peers.
E01_IMPLEMENTATION = ProductAnalysisImplementation(
    E01_DEFINITION,
    partial(
        prepare_document_analysis_implementation,
        E01_BINDING_DOCUMENT,
        prepare_e01_binding_document,
    ),
)
PRODUCT = ProviderProduct(
    product_id=DEFAULT_PRODUCT_ID,
    implementations=(E01_IMPLEMENTATION,),
    decode_document=decode_default_config,
)
