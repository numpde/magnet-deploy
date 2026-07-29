"""The deployed provider product."""

from functools import partial
from pathlib import Path

from magnet_provider.analysis_implementation_definition import (
    ProductAnalysisImplementation,
    prepare_document_analysis_implementation,
)
from magnet_provider.provider_product import ProviderProduct
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_DEFINITION,
    prepare_e01_binding_document,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.deployment_wiring import (
    E01DeploymentWiring,
)
from magnet_provider_products.default.config import decode_default_config


DEFAULT_PRODUCT_ID = "default"
_SECRET_DIRECTORY = Path("/run/secrets/magnet-provider")
E01_WIRING = E01DeploymentWiring(
    interpreter_config_container_path=(
        _SECRET_DIRECTORY / "openai-chat-completions.d"
    ),
)
# Product composition fixes E01's local peers and inputs. Operator policy may
# parameterize their behavior, but it cannot redirect the selected resources.
E01_IMPLEMENTATION = ProductAnalysisImplementation(
    E01_DEFINITION,
    partial(
        prepare_document_analysis_implementation,
        E01_WIRING.binding_document,
        partial(prepare_e01_binding_document, wiring=E01_WIRING),
    ),
)
PRODUCT = ProviderProduct(
    product_id=DEFAULT_PRODUCT_ID,
    implementations=(E01_IMPLEMENTATION,),
    decode_document=decode_default_config,
)
