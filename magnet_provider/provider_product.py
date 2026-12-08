"""Select the scientific offerings built into a Magnet provider image."""

from dataclasses import dataclass
import json
from types import ModuleType

from provider_core.configuration import ConfigurationSnapshot


@dataclass(frozen=True)
class ProviderProduct:
    product_id: str
    implementations: tuple[ModuleType, ...]

    def configure(self, raw: bytes) -> dict:
        """Reject obsolete lane policies instead of silently ignoring their meaning."""
        return self.configure_document(ConfigurationSnapshot.from_toml(raw).document)

    def configure_document(self, document: dict) -> dict:
        """Admit this product from the shared acquisition snapshot."""

        if not (set(document) == {"product_id", "api", "shared", "hello", "service", "logging", "diagnostics"}):
            raise ValueError("Cannot configure Magnet: provide product_id, api, shared, hello, service, logging and diagnostics settings.")

        if document["product_id"] != self.product_id:
            raise ValueError(f"Cannot configure Magnet: the image requires {self.product_id=}.")

        service = document["service"]

        if set(service) != {"policy", "limits", "maximum_preparations", "delivery_retry", "observation_recovery", "condition_recovery"}:
            raise ValueError("Cannot configure Magnet service: provide SDK pacing, limits, maximum_preparations, delivery_retry, observation_recovery and condition_recovery.")

        return document


def provider_contract_inventory(product: ProviderProduct) -> bytes:
    """Expose the native protocols required by this image's static offering roster."""

    return (
        json
        .dumps(
            {
                "product_id": product.product_id,
                "implementations": [
                    {
                        "implementation_ref": item.IMPLEMENTATION_REF,
                        "runner_ref": item.RUNNER_REF,
                        "runner_contract_id": item.RUNNER_CONTRACT_ID,
                    }
                    for item in product.implementations
                ],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        .encode()
    )
