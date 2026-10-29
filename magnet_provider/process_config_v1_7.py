"""Decode generic provider policy from process configuration v1-7."""

from __future__ import annotations

from pathlib import Path
import tomllib
from provider_core.delivery_client import DeliveryEndpoint

from magnet_provider.provider_policy import (
    AnalysisLanePolicy,
    ProviderSharedPolicy,
    ProviderDeliveryPolicy,
)
from magnet_provider.provider_product import DecodedProviderPolicy
from magnet_provider.run_generation import CreatedAtWindow
from magnet_provider.signing_identity import ProviderSigningIdentity


SCHEMA_ID = "magnet.provider.process.config.v1-7"
_Table = dict[str, object]
_TOP_LEVEL = frozenset(
    {
        "schema_id",
        "product_id",
        "signing_identity",
        "server_a",
        "shutdown",
        "hello",
        "delivery",
        "implementations",
    }
)
_LANE_FIELDS = frozenset(
    {
        "operational_poll_interval_seconds",
        "run_generation",
        "feed",
        "attempt_observation",
        "analysis_unavailable",
    }
)


def decode_provider_policy_v1_7(
    raw: bytes,
    /,
    *,
    expected_product_id: str,
    expected_implementation_refs: tuple[str, ...],
) -> DecodedProviderPolicy:
    """Validate product facts before lane bodies, in static product order."""

    document = _document(raw)
    if document["product_id"] != expected_product_id:
        raise ValueError(
            "provider configuration product_id does not match product"
        )
    implementations = _table(document, "implementations")
    if set(implementations) != set(expected_implementation_refs):
        raise ValueError(
            "provider configuration implementation refs do not match product"
        )
    return DecodedProviderPolicy(
        config_schema_id=SCHEMA_ID,
        signing_identity=_signing_identity(document),
        shared=_shared_policy(document),
        implementation_policies=tuple(
            (ref, _lane_policy(implementations[ref]))
            for ref in expected_implementation_refs
        ),
    )


def _document(raw: bytes) -> _Table:
    if type(raw) is not bytes:
        raise ValueError("provider configuration must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("provider configuration is not valid TOML") from None
    _require_fields("top level", document, required=_TOP_LEVEL)
    if document["schema_id"] != SCHEMA_ID:
        raise ValueError("provider configuration schema_id is not supported")
    return document


def _signing_identity(document: _Table) -> ProviderSigningIdentity:
    identity = _closed_table(
        document,
        "signing_identity",
        required=frozenset({"profile", "provider_ref", "credential_ref"}),
    )
    return ProviderSigningIdentity(
        profile=identity["profile"],
        provider_ref=identity["provider_ref"],
        credential_ref=identity["credential_ref"],
    )


def _shared_policy(document: _Table) -> ProviderSharedPolicy:
    server = _closed_table(
        document,
        "server_a",
        required=frozenset({"origin", "proxy_socket", "http_io_timeout_seconds", "retirement_seconds", "topology"}),
        optional=frozenset({"tls_ca_certificate_path"}),
    )
    shutdown = _closed_table(
        document,
        "shutdown",
        required=frozenset({"drain_timeout_seconds"}),
    )
    hello = _closed_table(
        document,
        "hello",
        required=frozenset(
            {"display_name", "description", "publication_interval_seconds"}
        ),
    )
    delivery = _closed_table(
        document,
        "delivery",
        required=frozenset({"socket_path", "socket_group_id", "exchange_seconds", "retirement_seconds"}),
    )
    ca_path = server.get("tls_ca_certificate_path")
    if ca_path is not None and type(ca_path) is not str:
        raise ValueError("provider configuration Server A TLS path is invalid")
    if type(ca_path) is str and (not ca_path or ca_path != ca_path.strip()):
        raise ValueError("provider configuration Server A TLS path is invalid")
    return ProviderSharedPolicy(
        server_a_origin=server["origin"],
        server_a_proxy_socket=server["proxy_socket"],
        server_a_http_io_timeout_seconds=(
            server["http_io_timeout_seconds"]
        ),
        server_a_retirement_seconds=server["retirement_seconds"],
        server_a_topology=server["topology"],
        server_a_tls_ca_certificate_path=(
            None if ca_path is None else Path(ca_path)
        ),
        shutdown_drain_timeout_seconds=(
            shutdown["drain_timeout_seconds"]
        ),
        hello_display_name=hello["display_name"],
        hello_description=hello["description"],
        hello_publication_interval_seconds=(
            hello["publication_interval_seconds"]
        ),
        delivery=ProviderDeliveryPolicy(
            endpoint=DeliveryEndpoint(
                server["origin"], document["signing_identity"]["provider_ref"],
                Path(delivery["socket_path"]), delivery["socket_group_id"],
            ),
            exchange_seconds=delivery["exchange_seconds"],
            retirement_seconds=delivery["retirement_seconds"],
        ),
    )


def _lane_policy(value: object) -> AnalysisLanePolicy:
    if type(value) is not dict:
        raise ValueError("provider configuration implementation must be a table")
    _require_fields("implementation", value, required=_LANE_FIELDS)
    generation = _closed_table(
        value,
        "run_generation",
        required=frozenset({"id", "not_before"}),
        optional=frozenset({"not_after"}),
    )
    feed = _closed_table(
        value,
        "feed",
        required=frozenset({"page_size", "maximum_pages"}),
    )
    observation = _closed_table(
        value,
        "attempt_observation",
        required=frozenset({"maximum_gap_seconds"}),
    )
    retry = _closed_table(
        value,
        "analysis_unavailable",
        required=frozenset(
            {
                "initial_retry_interval_seconds",
                "maximum_retry_interval_seconds",
            }
        ),
    )
    # Keep the generic lane schema visible here; binding-owned policy never
    # enters this projection.
    return AnalysisLanePolicy(
        generation_id=generation["id"],
        generation_scope=CreatedAtWindow(
            generation["not_before"],
            generation.get("not_after"),
        ),
        feed_page_size=feed["page_size"],
        feed_maximum_pages=feed["maximum_pages"],
        operational_poll_interval_seconds=(
            value["operational_poll_interval_seconds"]
        ),
        maximum_cancellation_observation_gap_seconds=(
            observation["maximum_gap_seconds"]
        ),
        analysis_unavailable_initial_retry_interval_seconds=(
            retry["initial_retry_interval_seconds"]
        ),
        analysis_unavailable_maximum_retry_interval_seconds=(
            retry["maximum_retry_interval_seconds"]
        ),
    )


def _table(document: _Table, name: str) -> _Table:
    value = document[name]
    if type(value) is not dict:
        raise ValueError(f"provider configuration [{name}] must be a table")
    return value


def _closed_table(
    document: _Table,
    name: str,
    *,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> _Table:
    value = _table(document, name)
    _require_fields(name, value, required=required, optional=optional)
    return value


def _require_fields(
    name: str,
    value: _Table,
    *,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> None:
    actual = set(value)
    if not required <= actual or actual - required - optional:
        raise ValueError(f"provider configuration {name} has invalid fields")
