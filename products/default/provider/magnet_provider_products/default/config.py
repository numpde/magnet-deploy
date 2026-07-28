"""Bind the default product from its generic process policy."""

from __future__ import annotations

from magnet_provider.analysis_lane import AnalysisLaneSpec
from magnet_provider.analysis_implementation_definition import (
    ProductAnalysisImplementation,
)
from magnet_provider.process_config_v1_2 import SCHEMA_ID, decode_provider_policy_v1_2
from magnet_provider.provider_product import ProviderExecutionPlan


def decode_default_config(
    raw: bytes,
    *,
    product_id: str,
    implementations: tuple[ProductAnalysisImplementation, ...],
) -> ProviderExecutionPlan:
    implementation_refs = tuple(
        item.definition.identity.implementation_ref for item in implementations
    )
    decoded = decode_provider_policy_v1_2(
        raw,
        expected_product_id=product_id,
        expected_capability_keys=implementation_refs,
    )
    lanes = tuple(
        AnalysisLaneSpec(
            item,
            decoded.require_lane_policy(
                item.definition.identity.implementation_ref
            ),
        )
        for item in implementations
    )
    return ProviderExecutionPlan(
        product_id=product_id,
        config_schema_id=SCHEMA_ID,
        shared=decoded.shared,
        lanes=lanes,
    )
