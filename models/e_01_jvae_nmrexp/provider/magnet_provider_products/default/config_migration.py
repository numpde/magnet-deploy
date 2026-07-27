"""Render the default product's resource-free legacy migration bundle."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from magnet_provider.process_config_v1_2 import render_provider_policy_v1_2
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    render_e01_binding_config_v1,
)
from magnet_provider_products.default import DEFAULT_CAPABILITY, DEFAULT_PRODUCT_ID
from magnet_provider_products.default.config_v1 import (
    DecodedDefaultConfigV1,
    decode_default_config_v1,
)


@dataclass(frozen=True, slots=True)
class DefaultConfigMigrationBundle:
    """Carry the two exact candidates derived from one validated v1 source."""

    source_id: str
    process_document: bytes
    e01_document: bytes


def render_default_config_migration(
    raw: bytes,
    /,
    *,
    maximum_shutdown_drain_seconds: float,
) -> DefaultConfigMigrationBundle:
    decoded = decode_default_config_v1(
        raw,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    return _render_decoded(raw, decoded)


def _render_decoded(
    raw: bytes, decoded: DecodedDefaultConfigV1
) -> DefaultConfigMigrationBundle:
    process = render_provider_policy_v1_2(
        product_id=DEFAULT_PRODUCT_ID,
        shared=decoded.shared,
        lanes=((DEFAULT_CAPABILITY.identity.key, decoded.lane),),
    )
    return DefaultConfigMigrationBundle(
        source_id=f"sha256:{sha256(raw).hexdigest()}",
        process_document=process,
        e01_document=render_e01_binding_config_v1(decoded.e01_binding),
    )
