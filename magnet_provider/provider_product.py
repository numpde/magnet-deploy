"""Describe the closed analysis implementations in one provider product."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.analysis_implementation import AnalysisImplementation
from magnet_provider.analysis_lane import ConfiguredAnalysisLane
from magnet_provider.provider_policy import AnalysisLanePolicy, ProviderSharedPolicy


@dataclass(frozen=True, slots=True)
class DecodedProviderPolicy:
    """Carry document-decoded policy keyed by implementation reference."""

    config_schema_id: str
    shared: ProviderSharedPolicy
    implementation_policies: tuple[tuple[str, AnalysisLanePolicy], ...]


@dataclass(frozen=True, slots=True)
class ConfiguredProvider:
    """Carry configured shared policy and product-ordered lanes."""

    config_schema_id: str
    shared: ProviderSharedPolicy
    lanes: tuple[ConfiguredAnalysisLane, ...]


class ProviderPolicyDecoder(Protocol):
    """Decode policy without receiving static implementations."""

    def __call__(
        self,
        raw: bytes,
        *,
        expected_product_id: str,
        expected_implementation_refs: tuple[str, ...],
    ) -> DecodedProviderPolicy: ...


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    product_id: str
    implementations: tuple[AnalysisImplementation, ...]
    decode_policy: ProviderPolicyDecoder

    def __post_init__(self) -> None:
        _require_unique_product_facts(self)

    def configure(self, raw: bytes, /) -> ConfiguredProvider:
        """Join decoded policy to this product's static implementations."""

        implementation_refs = tuple(
            implementation.identity.implementation_ref
            for implementation in self.implementations
        )
        decoded = self.decode_policy(
            raw,
            expected_product_id=self.product_id,
            expected_implementation_refs=implementation_refs,
        )
        decoded_refs = tuple(
            implementation_ref
            for implementation_ref, _policy in decoded.implementation_policies
        )
        if len(set(decoded_refs)) != len(decoded_refs):
            raise ValueError(
                "decoded provider policy implementation refs must be unique"
            )
        if set(decoded_refs) != set(implementation_refs):
            raise ValueError(
                "decoded provider policy implementation refs do not match product"
            )
        policies_by_ref = dict(decoded.implementation_policies)
        return ConfiguredProvider(
            config_schema_id=decoded.config_schema_id,
            shared=decoded.shared,
            lanes=tuple(
                ConfiguredAnalysisLane(
                    implementation=implementation,
                    policy=policies_by_ref[
                        implementation.identity.implementation_ref
                    ],
                )
                for implementation in self.implementations
            ),
        )


def provider_contract_inventory(product: ProviderProduct) -> bytes:
    """Render explicit runner requirements selected by this exact product."""

    implementations: list[JsonValue] = []
    for implementation in product.implementations:
        inventory: dict[str, JsonValue] = {
            "implementation_ref": implementation.identity.implementation_ref,
        }
        requirement = implementation.runner_requirement
        if requirement is not None:
            inventory |= {
                "runner_ref": requirement.runner_ref,
                "runner_contract_id": requirement.runner_contract_id,
            }
        implementations.append(inventory)
    return canonical_json_bytes(
        {"product_id": product.product_id, "implementations": implementations}
    )


def _require_unique_product_facts(product: ProviderProduct) -> None:
    keys = tuple(
        item.identity.implementation_ref for item in product.implementations
    )
    analysis_kinds = tuple(
        item.identity.analysis_kind_ref for item in product.implementations
    )
    state_slots = tuple(
        item.terminal_state_slot for item in product.implementations
    )
    _require_unique(keys, "implementation refs")
    _require_unique(analysis_kinds, "analysis kinds")
    _require_unique(state_slots, "terminal state slots")


def _require_unique(values: tuple[str, ...], fact_name: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"provider product {fact_name} must be unique")
