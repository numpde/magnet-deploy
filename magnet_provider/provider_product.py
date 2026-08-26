"""Describe the closed analysis implementations in one provider product."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Protocol

from magnet_provider.canonical_json import JsonValue, canonical_json_bytes
from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    is_implementation_ref,
)
from magnet_provider.analysis_lane import ConfiguredAnalysisLane
from magnet_provider.provider_policy import AnalysisLanePolicy, ProviderSharedPolicy
from magnet_provider.signing_identity import ProviderSigningIdentity


_PRODUCT_ID = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", re.ASCII)
_MAX_PRODUCT_ID_CHARACTERS = 128
_MAX_CONFIG_SCHEMA_ID_CHARACTERS = 1_024


@dataclass(frozen=True, slots=True)
class DecodedProviderPolicy:
    """Carry document-decoded policy keyed by implementation reference."""

    config_schema_id: str
    signing_identity: ProviderSigningIdentity
    shared: ProviderSharedPolicy
    implementation_policies: tuple[tuple[str, AnalysisLanePolicy], ...]

    def __post_init__(self) -> None:
        _require_config_schema_id(self.config_schema_id)
        if type(self.signing_identity) is not ProviderSigningIdentity:
            raise TypeError("signing_identity must be a ProviderSigningIdentity")
        if type(self.shared) is not ProviderSharedPolicy:
            raise TypeError("shared must be a ProviderSharedPolicy")
        if (
            type(self.implementation_policies) is not tuple
            or not self.implementation_policies
        ):
            raise TypeError("implementation_policies must be a nonempty tuple")
        refs: list[str] = []
        for pair in self.implementation_policies:
            if type(pair) is not tuple or len(pair) != 2:
                raise TypeError("implementation policy must be an exact pair")
            implementation_ref, policy = pair
            if not is_implementation_ref(implementation_ref):
                raise ValueError("implementation policy ref is invalid")
            if type(policy) is not AnalysisLanePolicy:
                raise TypeError(
                    "implementation policy must be an AnalysisLanePolicy"
                )
            refs.append(implementation_ref)
        _require_unique(
            tuple(refs),
            "provider product decoded implementation refs",
        )


@dataclass(frozen=True, slots=True)
class ConfiguredProvider:
    """Carry the complete runtime product in configured lane order."""

    product_id: str
    config_schema_id: str
    signing_identity: ProviderSigningIdentity
    shared: ProviderSharedPolicy
    lanes: tuple[ConfiguredAnalysisLane, ...]

    def __post_init__(self) -> None:
        _require_product_id(self.product_id)
        _require_config_schema_id(self.config_schema_id)
        if type(self.signing_identity) is not ProviderSigningIdentity:
            raise TypeError("signing_identity must be a ProviderSigningIdentity")
        if type(self.shared) is not ProviderSharedPolicy:
            raise TypeError("shared must be a ProviderSharedPolicy")
        if type(self.lanes) is not tuple or not self.lanes:
            raise TypeError("lanes must be a nonempty tuple")
        if any(type(lane) is not ConfiguredAnalysisLane for lane in self.lanes):
            raise TypeError("lanes must contain ConfiguredAnalysisLane values")
        _require_unique_implementation_facts(
            tuple(lane.implementation for lane in self.lanes),
            owner="configured provider",
        )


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
        _require_product_id(self.product_id)
        if type(self.implementations) is not tuple or not self.implementations:
            raise TypeError("implementations must be a nonempty tuple")
        if any(
            type(implementation) is not AnalysisImplementation
            for implementation in self.implementations
        ):
            raise TypeError(
                "implementations must contain AnalysisImplementation values"
            )
        if not callable(self.decode_policy):
            raise TypeError("decode_policy must be callable")
        _require_unique_implementation_facts(
            self.implementations,
            owner="provider product",
        )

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
        if type(decoded) is not DecodedProviderPolicy:
            raise TypeError("policy decoder must return a DecodedProviderPolicy")
        decoded_refs = tuple(
            implementation_ref
            for implementation_ref, _policy in decoded.implementation_policies
        )
        if set(decoded_refs) != set(implementation_refs):
            raise ValueError(
                "decoded provider policy implementation refs do not match product"
            )
        policies_by_ref = dict(decoded.implementation_policies)
        return ConfiguredProvider(
            product_id=self.product_id,
            config_schema_id=decoded.config_schema_id,
            signing_identity=decoded.signing_identity,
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

    if type(product) is not ProviderProduct:
        raise TypeError("product must be a ProviderProduct")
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


def _require_product_id(value: object) -> None:
    if (
        type(value) is not str
        or len(value) > _MAX_PRODUCT_ID_CHARACTERS
        or _PRODUCT_ID.fullmatch(value) is None
    ):
        raise ValueError("product_id must be a bounded lower-snake identifier")


def _require_unique_implementation_facts(
    implementations: tuple[AnalysisImplementation, ...],
    *,
    owner: str,
) -> None:
    keys = tuple(
        item.identity.implementation_ref for item in implementations
    )
    analysis_kinds = tuple(
        item.identity.analysis_kind_ref for item in implementations
    )
    _require_unique(keys, f"{owner} implementation refs")
    _require_unique(analysis_kinds, f"{owner} analysis kinds")


def _require_unique(values: tuple[str, ...], fact_name: str) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{fact_name} must be unique")


def _require_config_schema_id(value: object) -> None:
    if (
        type(value) is not str
        or not value
        or len(value) > _MAX_CONFIG_SCHEMA_ID_CHARACTERS
        or "\0" in value
    ):
        raise ValueError("config_schema_id must be bounded nonempty UTF-8 text")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ValueError(
            "config_schema_id must be bounded nonempty UTF-8 text"
        ) from None
