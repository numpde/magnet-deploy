"""Bind the default product from its generic process policy."""

from __future__ import annotations

from magnet_provider.capability_definition import (
    CapabilityBindingPreparer,
    CapabilityDefinition,
)
from magnet_provider.capability_lane import CapabilityLaneSpec
from magnet_provider.process_config_v1_2 import SCHEMA_ID, decode_provider_policy_v1_2
from magnet_provider.provider_product import ProviderExecutionPlan


def decode_default_config(
    raw: bytes,
    *,
    product_id: str,
    capability: CapabilityDefinition,
    prepare_binding: CapabilityBindingPreparer,
) -> ProviderExecutionPlan:
    decoded = decode_provider_policy_v1_2(
        raw,
        expected_product_id=product_id,
        expected_capability_keys=(capability.identity.key,),
    )
    policy = decoded.require_lane_policy(capability.identity.key)
    spec = CapabilityLaneSpec(
        capability,
        policy,
        prepare_binding,
    )
    return ProviderExecutionPlan(
        product_id=product_id,
        config_schema_id=SCHEMA_ID,
        shared=decoded.shared,
        lanes=(spec,),
    )
