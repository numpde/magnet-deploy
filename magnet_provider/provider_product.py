"""Describe the closed analysis implementations in one provider product."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.analysis_lane import AnalysisLaneSpec
from magnet_provider.analysis_implementation_definition import (
    ProductAnalysisImplementation,
)
from magnet_provider.provider_policy import ProviderSharedPolicy


class ProviderConfigDecoder(Protocol):
    """Decode the document format statically selected by one product."""

    def __call__(
        self,
        raw: bytes,
        *,
        product_id: str,
        implementations: tuple[ProductAnalysisImplementation, ...],
    ) -> ProviderExecutionPlan: ...


@dataclass(frozen=True, slots=True)
class ProviderExecutionPlan:
    """Carry configured product identity, shared policy, and ordered lanes."""

    product_id: str
    config_schema_id: str
    shared: ProviderSharedPolicy
    lanes: tuple[AnalysisLaneSpec, ...]


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    product_id: str
    implementations: tuple[ProductAnalysisImplementation, ...]
    decode_document: ProviderConfigDecoder

    def __post_init__(self) -> None:
        _require_unique_product_facts(self)

    def decode_config(self, raw: bytes, /) -> ProviderExecutionPlan:
        """Decode through the document contract selected by this product."""

        return self.decode_document(
            raw,
            product_id=self.product_id,
            implementations=self.implementations,
        )


def provider_contract_inventory(product: ProviderProduct) -> bytes:
    """Render the runner contracts selected by this exact product."""

    identities = (
        implementation.definition.identity
        for implementation in product.implementations
    )
    implementations: list[JsonValue] = [
        {
            "implementation_ref": identity.implementation_ref,
            "runner_ref": identity.runner_ref,
            "runner_contract_id": identity.runner_contract_id,
        }
        for identity in identities
    ]
    return canonical_json_bytes(
        {"product_id": product.product_id, "implementations": implementations}
    )


def _require_unique_product_facts(product: ProviderProduct) -> None:
    definitions = tuple(item.definition for item in product.implementations)
    keys = tuple(item.identity.implementation_ref for item in definitions)
    analysis_kinds = tuple(
        item.identity.analysis_kind_ref for item in definitions
    )
    state_slots = tuple(item.terminal_state_slot for item in definitions)
    _require_unique(keys, "implementation refs")
    _require_unique(analysis_kinds, "analysis kinds")
    _require_unique(state_slots, "terminal state slots")


def _require_unique(values: tuple[str, ...], fact_name: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"provider product {fact_name} must be unique")


def require_product_execution_plan(
    product: ProviderProduct,
    plan: ProviderExecutionPlan,
) -> ProviderExecutionPlan:
    """Require configured identity and exact static implementation order."""

    if plan.product_id != product.product_id:
        raise ValueError("execution plan does not match provider product identity")
    actual = tuple(lane.implementation for lane in plan.lanes)
    if len(actual) != len(product.implementations) or any(
        item is not expected
        for item, expected in zip(actual, product.implementations, strict=True)
    ):
        raise ValueError("execution plan does not match provider product order")
    return plan
