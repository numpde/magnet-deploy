"""Select the scientific offerings built into a Magnet provider image."""

from dataclasses import dataclass
import json
import tomllib
from types import ModuleType


@dataclass(frozen=True)
class ProviderProduct:
    product_id: str
    implementations: tuple[ModuleType, ...]

    def configure(self, raw: bytes) -> dict:
        """Reject obsolete lane policies instead of silently ignoring their meaning."""
        document = tomllib.loads(raw.decode("utf-8"))

        if not (set(document) == {"product_id", "api", "shared", "hello", "service", "logging", "diagnostics"}):
            raise ValueError("Cannot configure Magnet: provide product_id, api, shared, hello, service, logging and diagnostics settings.")

        if document["product_id"] != self.product_id:
            raise ValueError(f"Cannot configure Magnet: the image requires {self.product_id=}.")

        service = document["service"]

        if set(service) != {"policy", "limits", "delivery_retry", "observation_recovery", "condition_recovery"}:
            raise ValueError("Cannot configure Magnet service: provide SDK pacing, limits, delivery_retry, observation_recovery and condition_recovery.")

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
