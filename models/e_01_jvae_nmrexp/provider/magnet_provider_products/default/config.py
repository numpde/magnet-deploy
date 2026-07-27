"""Bridge deployed v1 and bundled v1-2 configuration for the default product."""

from __future__ import annotations

import tomllib

from magnet_provider.capability_definition import (
    CapabilityBindingPreparer,
    CapabilityDefinition,
)
from magnet_provider.capability_lane import CapabilityLaneSpec
from magnet_provider.process_config_v1_2 import (
    SCHEMA_ID as V1_2_SCHEMA_ID,
    decode_provider_policy_v1_2,
)
from magnet_provider.provider_product import ProviderExecutionPlan
from magnet_provider_products.default.config_v1 import decode_config_v1


def decode_default_config(
    raw: bytes,
    *,
    product_id: str,
    capability: CapabilityDefinition,
    prepare_binding: CapabilityBindingPreparer,
    maximum_shutdown_drain_seconds: float,
) -> ProviderExecutionPlan:
    if _schema_id(raw) != V1_2_SCHEMA_ID:
        # Legacy decoding remains authoritative for documents not declaring
        # v1-2. Remove it only after every maintained deployment has a v1-2
        # receipt, successful bridge startup evidence, and an elapsed rollback
        # window.
        return decode_config_v1(
            raw,
            product_id=product_id,
            maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
        )
    return _decode_v1_2(raw, product_id, capability, prepare_binding)


def _decode_v1_2(
    raw: bytes,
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
        config_schema_id=V1_2_SCHEMA_ID,
        shared=decoded.shared,
        lanes=(spec,),
    )


def _schema_id(raw: object) -> object:
    if type(raw) is not bytes:
        return None
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        return None
    if type(document) is not dict:
        return None
    return document.get("schema_id")
