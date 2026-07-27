"""Decode generic provider policy from process configuration v1-2."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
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


def render_provider_policy_v1_2(
    *,
    product_id: str,
    shared: ProviderSharedPolicy,
    lanes: tuple[tuple[str, CapabilityLanePolicy], ...],
) -> bytes:
    """Render the closed schema and reject any semantic round-trip drift."""

    keys = _require_render_inputs(product_id, shared, lanes)
    sections = [_render_header(product_id), _render_shared(shared)]
    sections.extend(_render_lane(key, policy) for key, policy in lanes)
    rendered = ("\n\n".join(sections) + "\n").encode("utf-8")
    decoded = decode_provider_policy_v1_2(
        rendered,
        expected_product_id=product_id,
        expected_capability_keys=keys,
    )
    if decoded.shared != shared or decoded.lanes != lanes:
        raise ValueError("rendered provider policy changed validated semantics")
    return rendered


def _require_render_inputs(
    product_id: object,
    shared: object,
    lanes: object,
) -> tuple[str, ...]:
    if type(product_id) is not str or type(shared) is not ProviderSharedPolicy:
        raise TypeError("provider policy render inputs have invalid types")
    if type(lanes) is not tuple or not lanes:
        raise TypeError("provider policy lanes must be a non-empty exact tuple")
    if any(not _is_lane_pair(item) for item in lanes):
        raise TypeError("provider policy lanes contain an invalid pair")
    keys = tuple(key for key, _policy in lanes)
    if len(set(keys)) != len(keys):
        raise ValueError("provider policy lane keys must be unique")
    return keys


def _is_lane_pair(value: object) -> bool:
    return (
        type(value) is tuple
        and len(value) == 2
        and type(value[0]) is str
        and type(value[1]) is CapabilityLanePolicy
    )


def _render_header(product_id: str) -> str:
    return f"schema_id = {_string(SCHEMA_ID)}\nproduct_id = {_string(product_id)}"


def _render_shared(shared: ProviderSharedPolicy) -> str:
    return "\n\n".join((_render_server(shared), _render_shutdown(shared)))


def _render_server(shared: ProviderSharedPolicy) -> str:
    lines = [
        "[server_a]",
        f"origin = {_string(shared.server_a_origin)}",
        f"http_io_timeout_seconds = {shared.server_a_http_io_timeout_seconds!r}",
    ]
    if shared.server_a_tls_ca_certificate_path is not None:
        lines.append(
            "tls_ca_certificate_path = "
            f"{_string(str(shared.server_a_tls_ca_certificate_path))}"
        )
    return "\n".join(lines)


def _render_shutdown(shared: ProviderSharedPolicy) -> str:
    return (
        "[shutdown]\ndrain_timeout_seconds = "
        f"{shared.shutdown_drain_timeout_seconds!r}"
    )


def _render_lane(key: str, policy: CapabilityLanePolicy) -> str:
    table = f"capabilities.{_string(key)}"
    return "\n\n".join(
        (
            _render_lane_root(table, policy),
            _render_generation(table, policy),
            _render_feed(table, policy),
            _render_availability(table, policy),
        )
    )


def _render_lane_root(table: str, policy: CapabilityLanePolicy) -> str:
    return (
        f"[{table}]\noperational_poll_interval_seconds = "
        f"{policy.operational_poll_interval_seconds!r}"
    )


def _render_generation(table: str, policy: CapabilityLanePolicy) -> str:
    lines = [
        f"[{table}.run_generation]",
        f"id = {_string(policy.generation_id)}",
        f"not_before = {_utc(policy.not_before)}",
    ]
    if policy.not_after is not None:
        lines.append(f"not_after = {_utc(policy.not_after)}")
    return "\n".join(lines)


def _render_feed(table: str, policy: CapabilityLanePolicy) -> str:
    return (
        f"[{table}.feed]\n"
        f"page_size = {policy.feed_page_size}\n"
        f"maximum_pages = {policy.feed_maximum_pages}"
    )


def _render_availability(table: str, policy: CapabilityLanePolicy) -> str:
    return (
        f"[{table}.attempt_observation]\nmaximum_gap_seconds = "
        f"{policy.maximum_cancellation_observation_gap_seconds!r}\n\n"
        f"[{table}.analysis_unavailable]\ninitial_retry_interval_seconds = "
        f"{policy.analysis_unavailable_initial_retry_interval_seconds!r}\n"
        "maximum_retry_interval_seconds = "
        f"{policy.analysis_unavailable_maximum_retry_interval_seconds!r}"
    )


def _string(value: str) -> str:
    # JSON strings are a TOML basic-string subset when scalar Unicode remains
    # literal; ASCII escaping would encode astral characters as invalid TOML
    # surrogate pairs.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _utc(value: datetime) -> str:
    # CapabilityLanePolicy already requires exact datetime values with UTC.
    return value.isoformat().replace("+00:00", "Z")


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
