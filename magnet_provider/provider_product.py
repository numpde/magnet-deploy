"""Describe the closed capability set selected for one provider product."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from magnet_provider.capability_definition import CapabilityDefinition

if TYPE_CHECKING:
    from magnet_provider.startup_documents import ProviderProcessConfig


class ProviderConfigDecoder(Protocol):
    """Decode the document format statically selected by one product."""

    def __call__(
        self,
        raw: bytes,
        *,
        maximum_shutdown_drain_seconds: float,
    ) -> ProviderProcessConfig: ...


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    capabilities: tuple[CapabilityDefinition, ...]
    decode_config: ProviderConfigDecoder

    def __post_init__(self) -> None:
        _validate_product(self)


def _validate_product(product: ProviderProduct) -> None:
    if type(product) is not ProviderProduct:
        raise TypeError("product must be an exact ProviderProduct")
    if type(product.capabilities) is not tuple or not product.capabilities:
        raise TypeError("capabilities must be a non-empty exact tuple")
    if any(type(item) is not CapabilityDefinition for item in product.capabilities):
        raise TypeError("capabilities must contain exact CapabilityDefinition values")
    if not callable(product.decode_config):
        raise TypeError("decode_config must be callable")
    _require_unique_product_facts(product)


def _require_unique_product_facts(product: ProviderProduct) -> None:
    keys = tuple(item.identity.key for item in product.capabilities)
    analysis_kinds = tuple(
        item.identity.analysis_kind_ref for item in product.capabilities
    )
    state_slots = tuple(item.terminal_state_slot for item in product.capabilities)
    _require_unique(keys, "capability keys")
    _require_unique(analysis_kinds, "analysis kinds")
    _require_unique(state_slots, "terminal state slots")


def _require_unique(values: tuple[str, ...], fact_name: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"provider product {fact_name} must be unique")
