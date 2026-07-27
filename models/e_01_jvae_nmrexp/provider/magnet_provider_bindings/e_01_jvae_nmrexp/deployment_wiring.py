"""Own the deployment paths and private endpoint selected by E01."""

from dataclasses import dataclass
from pathlib import Path

from magnet_provider.local_input import LocalDocumentSpec
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    MAXIMUM_DOCUMENT_BYTES,
)


@dataclass(frozen=True, slots=True)
class E01DeploymentWiring:
    capability_key: str
    binding_config_container_path: Path
    interpreter_config_container_path: Path
    provider_session_directory: Path
    runner_session_directory: Path
    runner_socket_name: str
    runner_service_name: str
    session_volume_name: str

    @property
    def binding_document(self) -> LocalDocumentSpec:
        return LocalDocumentSpec(
            self.binding_config_container_path, MAXIMUM_DOCUMENT_BYTES
        )

    @property
    def provider_runner_socket_path(self) -> Path:
        return self.provider_session_directory / self.runner_socket_name

    @property
    def runner_socket_path(self) -> Path:
        return self.runner_session_directory / self.runner_socket_name
