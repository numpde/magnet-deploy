"""The deployed provider product."""

from functools import partial
from pathlib import Path

from magnet_provider.analysis_implementation_definition import (
    prepare_document_analysis_implementation,
)
from magnet_provider.capability_lane import ProductAnalysisImplementation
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
_CONFIG_DIRECTORY = Path("/run/config/magnet-provider")
_SECRET_DIRECTORY = Path("/run/secrets/magnet-provider")
# TODO(composition): Runtime endpoint paths and model-owned Compose mounts are
# still peer declarations. Give them one product-owned projection before changing
# this topology or adding another capability; do not restore textual drift tests.
E01_WIRING = E01DeploymentWiring(
    capability_key=E01_DEFINITION.identity.implementation_ref,
    binding_config_container_path=_CONFIG_DIRECTORY / "capabilities/e01.toml",
    interpreter_config_container_path=(
        _SECRET_DIRECTORY / "openai-chat-completions.d"
    ),
    provider_session_directory=Path("/run/magnet/capabilities/e01"),
    runner_session_directory=Path("/run/magnet"),
    runner_socket_name="runner.sock",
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
