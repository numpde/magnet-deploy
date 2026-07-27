"""Describe the closed capability set selected for one provider product."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Protocol

from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.capability_lane import CapabilityLaneSpec
from magnet_provider.provider_policy import ProviderSharedPolicy


_PRODUCT_ID = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", re.ASCII)
_CONFIG_SCHEMA_ID = re.compile(
    r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*",
    re.ASCII,
)
_MAX_PRODUCT_ID_CHARACTERS = 128
_MAX_CONFIG_SCHEMA_ID_CHARACTERS = 128
MAXIMUM_PROVIDER_CONFIG_BYTES = 64 * 1024


class ProviderConfigDecoder(Protocol):
    """Decode the document format statically selected by one product."""

    def __call__(
        self,
        raw: bytes,
        *,
        maximum_shutdown_drain_seconds: float,
    ) -> ProviderExecutionPlan: ...


@dataclass(frozen=True, slots=True)
class ProviderExecutionPlan:
    """Carry configured product identity, shared policy, and ordered lanes."""

    product_id: str
    config_schema_id: str
    shared: ProviderSharedPolicy
    lanes: tuple[CapabilityLaneSpec, ...]

    def __post_init__(self) -> None:
        _validate_product_id(self.product_id)
        if (
            type(self.config_schema_id) is not str
            or len(self.config_schema_id) > _MAX_CONFIG_SCHEMA_ID_CHARACTERS
            or _CONFIG_SCHEMA_ID.fullmatch(self.config_schema_id) is None
        ):
            raise ValueError("config_schema_id must be a bounded schema token")
        if type(self.shared) is not ProviderSharedPolicy:
            raise TypeError("shared must be an exact ProviderSharedPolicy")
        if type(self.lanes) is not tuple or not self.lanes:
            raise TypeError("lanes must be a non-empty exact tuple")
        if any(type(item) is not CapabilityLaneSpec for item in self.lanes):
            raise TypeError("lanes must contain exact CapabilityLaneSpec values")


@dataclass(frozen=True, slots=True)
class ProviderProduct:
    product_id: str
    capabilities: tuple[CapabilityDefinition, ...]
    decode_config: ProviderConfigDecoder

    def __post_init__(self) -> None:
        _validate_product(self)


def _validate_product(product: ProviderProduct) -> None:
    if type(product) is not ProviderProduct:
        raise TypeError("product must be an exact ProviderProduct")
    _validate_product_id(product.product_id)
    if type(product.capabilities) is not tuple or not product.capabilities:
        raise TypeError("capabilities must be a non-empty exact tuple")
    if any(type(item) is not CapabilityDefinition for item in product.capabilities):
        raise TypeError("capabilities must contain exact CapabilityDefinition values")
    if not callable(product.decode_config):
        raise TypeError("decode_config must be callable")
    _require_unique_product_facts(product)


def _validate_product_id(value: object) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_PRODUCT_ID_CHARACTERS
        or _PRODUCT_ID.fullmatch(value) is None
    ):
        raise ValueError("product_id must be a bounded lower-snake identifier")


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


def require_product_execution_plan(
    product: ProviderProduct,
    plan: ProviderExecutionPlan,
) -> ProviderExecutionPlan:
    """Require configured identity and exact static capability composition."""

    if type(plan) is not ProviderExecutionPlan:
        raise TypeError("decoder must return an exact ProviderExecutionPlan")
    if plan.product_id != product.product_id:
        raise ValueError("execution plan does not match provider product identity")
    definitions = tuple(lane.definition for lane in plan.lanes)
    if len(definitions) != len(product.capabilities) or any(
        actual is not expected
        for actual, expected in zip(definitions, product.capabilities, strict=True)
    ):
        raise ValueError("execution plan does not match provider product order")
    return plan
