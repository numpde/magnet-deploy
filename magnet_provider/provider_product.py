"""Describe the closed capability set selected for one provider product."""

from __future__ import annotations

from dataclasses import dataclass

from magnet_provider.capability_definition import CapabilityDefinition


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    capabilities: tuple[CapabilityDefinition, ...]

    def __post_init__(self) -> None:
        _validate_product(self)


def _validate_product(product: ProviderProduct) -> None:
    if type(product) is not ProviderProduct:
        raise TypeError("product must be an exact ProviderProduct")
    if type(product.capabilities) is not tuple or not product.capabilities:
        raise TypeError("capabilities must be a non-empty exact tuple")
    if any(type(item) is not CapabilityDefinition for item in product.capabilities):
        raise TypeError("capabilities must contain exact CapabilityDefinition values")
    _require_unique_product_facts(product)


def _require_unique_product_facts(product: ProviderProduct) -> None:
    keys = tuple(item.identity.key for item in product.capabilities)
    analysis_kinds = tuple(
        item.identity.analysis_kind_ref for item in product.capabilities
    )
    if len(set(keys)) != len(keys):
        raise ValueError("provider product capability keys must be unique")
    if len(set(analysis_kinds)) != len(analysis_kinds):
        raise ValueError("provider product analysis kinds must be unique")
