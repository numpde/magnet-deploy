"""Decode generic provider policy from process configuration v1-2."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib

from magnet_provider.provider_policy import CapabilityLanePolicy, ProviderSharedPolicy


SCHEMA_ID = "magnet.provider.process.config.v1-2"
_Table = dict[str, object]
_TOP_LEVEL = frozenset(
    {"schema_id", "product_id", "server_a", "shutdown", "capabilities"}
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


@dataclass(frozen=True, slots=True)
class _DecodedProviderPolicyV1_2:
    shared: ProviderSharedPolicy
    lanes: tuple[tuple[str, CapabilityLanePolicy], ...]

    def require_lane_policy(self, capability_key: str, /) -> CapabilityLanePolicy:
        for key, policy in self.lanes:
            if key == capability_key:
                return policy
        raise ValueError("provider policy does not contain the required capability")


def decode_provider_policy_v1_2(
    raw: bytes,
    /,
    *,
    expected_product_id: str,
    expected_capability_keys: tuple[str, ...],
) -> _DecodedProviderPolicyV1_2:
    """Validate product facts before lane bodies, in static product order."""

    document = _document(raw)
    if document["product_id"] != expected_product_id:
        raise ValueError("provider configuration product_id does not match product")
    capabilities = _table(document, "capabilities")
    if set(capabilities) != set(expected_capability_keys):
        raise ValueError("provider configuration capability keys do not match product")
    return _DecodedProviderPolicyV1_2(
        _shared_policy(document),
        tuple(
            (key, _lane_policy(capabilities[key]))
            for key in expected_capability_keys
        ),
    )


def _document(raw: bytes) -> _Table:
    if type(raw) is not bytes:
        raise ValueError("provider configuration must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("provider configuration is not valid TOML") from None
    _require_fields("top level", document, _TOP_LEVEL)
    if document["schema_id"] != SCHEMA_ID:
        raise ValueError("provider configuration schema_id is not supported")
    return document


def _shared_policy(document: _Table) -> ProviderSharedPolicy:
    server = _closed_table(
        document,
        "server_a",
        frozenset({"origin", "http_io_timeout_seconds"}),
        frozenset({"tls_ca_certificate_path"}),
    )
    shutdown = _closed_table(
        document,
        "shutdown",
        frozenset({"drain_timeout_seconds"}),
    )
    ca_path = server.get("tls_ca_certificate_path")
    if ca_path is not None and type(ca_path) is not str:
        raise ValueError("provider configuration Server A TLS path is invalid")
    if type(ca_path) is str and (not ca_path or ca_path != ca_path.strip()):
        raise ValueError("provider configuration Server A TLS path is invalid")
    try:
        return ProviderSharedPolicy(
            server_a_origin=server["origin"],  # type: ignore[arg-type]
            server_a_http_io_timeout_seconds=(  # type: ignore[arg-type]
                server["http_io_timeout_seconds"]
            ),
            server_a_tls_ca_certificate_path=(
                None if ca_path is None else Path(ca_path)
            ),
            shutdown_drain_timeout_seconds=(  # type: ignore[arg-type]
                shutdown["drain_timeout_seconds"]
            ),
        )
    except (TypeError, ValueError) as error:
        raise ValueError(str(error)) from None


def _lane_policy(value: object) -> CapabilityLanePolicy:
    if type(value) is not dict:
        raise ValueError("provider configuration capability must be a table")
    _require_fields("capability", value, _LANE_FIELDS)
    return _construct_lane_policy(value, *_lane_policy_tables(value))


def _lane_policy_tables(
    value: _Table,
) -> tuple[_Table, _Table, _Table, _Table]:
    generation = _closed_table(
        value,
        "run_generation",
        frozenset({"id", "not_before"}),
        frozenset({"not_after"}),
    )
    feed = _closed_table(
        value,
        "feed",
        frozenset({"page_size", "maximum_pages"}),
    )
    observation = _closed_table(
        value,
        "attempt_observation",
        frozenset({"maximum_gap_seconds"}),
    )
    retry = _closed_table(
        value,
        "analysis_unavailable",
        frozenset({"initial_retry_interval_seconds", "maximum_retry_interval_seconds"}),
    )
    return generation, feed, observation, retry


def _construct_lane_policy(
    value: _Table,
    generation: _Table,
    feed: _Table,
    observation: _Table,
    retry: _Table,
) -> CapabilityLanePolicy:
    # Keep the generic lane schema visible here; binding-owned policy never
    # enters this projection.
    try:
        return CapabilityLanePolicy(
            generation_id=generation["id"],  # type: ignore[arg-type]
            not_before=generation["not_before"],  # type: ignore[arg-type]
            not_after=generation.get("not_after"),  # type: ignore[arg-type]
            feed_page_size=feed["page_size"],  # type: ignore[arg-type]
            feed_maximum_pages=feed["maximum_pages"],  # type: ignore[arg-type]
            operational_poll_interval_seconds=(  # type: ignore[arg-type]
                value["operational_poll_interval_seconds"]
            ),
            maximum_cancellation_observation_gap_seconds=(  # type: ignore[arg-type]
                observation["maximum_gap_seconds"]
            ),
            analysis_unavailable_initial_retry_interval_seconds=(
                retry["initial_retry_interval_seconds"]
            ),  # type: ignore[arg-type]
            analysis_unavailable_maximum_retry_interval_seconds=(
                retry["maximum_retry_interval_seconds"]
            ),  # type: ignore[arg-type]
        )
    except (TypeError, ValueError) as error:
        raise ValueError(str(error)) from None


def _table(document: _Table, name: str) -> _Table:
    value = document[name]
    if type(value) is not dict:
        raise ValueError(f"provider configuration [{name}] must be a table")
    return value


def _closed_table(
    document: _Table,
    name: str,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> _Table:
    value = _table(document, name)
    _require_fields(name, value, required, optional)
    return value


def _require_fields(
    name: str,
    value: _Table,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
) -> None:
    actual = set(value)
    if not required <= actual or actual - required - optional:
        raise ValueError(f"provider configuration {name} has invalid fields")
