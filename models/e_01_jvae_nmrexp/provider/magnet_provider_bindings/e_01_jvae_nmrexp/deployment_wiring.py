"""Own the deployment paths and private endpoint selected by E01."""

from dataclasses import dataclass
from pathlib import Path

from magnet_provider.local_input import LocalDocumentSpec
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    MAXIMUM_DOCUMENT_BYTES,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import IDENTITY
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_contract import (
    RUNNER_SOCKET_NAME,
)


_BINDING_CONFIG_ROOT = Path("/run/config/magnet-provider/capabilities")
_PROVIDER_SESSION_ROOT = Path("/run/magnet/capabilities")


@dataclass(frozen=True, slots=True)
class E01DeploymentWiring:
    interpreter_config_container_path: Path

    @property
    def binding_config_container_path(self) -> Path:
        return _BINDING_CONFIG_ROOT / f"{IDENTITY.implementation_ref}.toml"

    @property
    def binding_document(self) -> LocalDocumentSpec:
        return LocalDocumentSpec(
            self.binding_config_container_path, MAXIMUM_DOCUMENT_BYTES
        )

    @property
    def provider_runner_socket_path(self) -> Path:
        return (
            _PROVIDER_SESSION_ROOT
            / IDENTITY.implementation_ref
            / RUNNER_SOCKET_NAME
        )
