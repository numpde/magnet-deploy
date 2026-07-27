"""Decode the default product's deployed singleton v1 configuration."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import math
from pathlib import Path
import tomllib

from magnet_provider.capability_lane import CapabilityLaneSpec
from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider.provider_policy import (
    CapabilityLanePolicy,
    ProviderSharedPolicy,
    require_shutdown_drain_limit,
)
from magnet_provider.provider_product import ProviderExecutionPlan
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_CAPABILITY,
    prepare_e01_binding,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import (
    E01BindingConfig,
    E01InterpreterPolicy,
    E01RunnerPolicy,
    E01_MAX_RUNNER_STARTUP_SECONDS,
)


_SCHEMA_ID = "magnet.provider.process.config.v1"
_ConfigTable = dict[str, object]
# Tuple order is part of the deployed v1 contract: it decides which malformed
# table is reported when more than one section is invalid.
_TABLE_SCHEMAS = (
    (
        "server_a",
        frozenset({"origin", "http_io_timeout_seconds"}),
        frozenset({"tls_ca_certificate_path"}),
    ),
    ("attempt_observation", frozenset({"maximum_gap_seconds"}), frozenset()),
    (
        "run_generation",
        frozenset({"id", "not_before"}),
        frozenset({"not_after"}),
    ),
    (
        "feed",
        frozenset({"page_size", "maximum_pages", "poll_interval_seconds"}),
        frozenset(),
    ),
    (
        "runner",
        frozenset({"startup_timeout_seconds", "request_timeout_seconds"}),
        frozenset(),
    ),
    (
        "interpreter",
        frozenset(
            {
                "request_timeout_seconds",
                "turn_timeout_seconds",
                "interpretation_timeout_seconds",
            }
        ),
        frozenset(),
    ),
    (
        "analysis_unavailable",
        frozenset(
            {
                "initial_retry_interval_seconds",
                "maximum_retry_interval_seconds",
            }
        ),
        frozenset(),
    ),
    ("shutdown", frozenset({"drain_timeout_seconds"}), frozenset()),
)
_TOP_LEVEL_FIELDS = frozenset(name for name, _required, _optional in _TABLE_SCHEMAS)
_TOP_LEVEL_FIELDS |= {"schema_id"}


@dataclass(frozen=True, slots=True)
class _E01PolicyFields:
    runner_startup: float
    runner_request: float
    interpreter_request: float
    interpreter_turn: float
    interpretation: float


@dataclass(frozen=True, slots=True)
class DecodedDefaultConfigV1:
    """Retain the validated legacy facts needed by runtime and migration."""

    shared: ProviderSharedPolicy
    lane: CapabilityLanePolicy
    e01_binding: E01BindingConfig


def decode_config_v1(
    raw: bytes,
    *,
    product_id: str,
    maximum_shutdown_drain_seconds: float,
) -> ProviderExecutionPlan:
    """Return the exact configured E01 lane without acquiring resources."""

    decoded = decode_default_config_v1(
        raw,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    return _execution_plan(product_id, decoded)


def decode_default_config_v1(
    raw: bytes,
    *,
    maximum_shutdown_drain_seconds: float,
) -> DecodedDefaultConfigV1:
    """Decode legacy bytes once for both runtime and migration projection."""

    document = _document(raw)
    tables = _tables(document)
    startup = _runner_startup(tables["runner"])
    ca_path = _server_a_ca(tables["server_a"])
    e01_values = _e01_values(tables, startup)
    shared = _shared_policy(tables, ca_path)
    lane = _lane_policy(tables)
    # V1 checks early to preserve which error wins when several fields are bad.
    require_shutdown_drain_limit(shared, maximum_shutdown_drain_seconds)
    binding = _typed_e01_binding(e01_values)
    return DecodedDefaultConfigV1(shared, lane, binding)


def _document(raw: bytes) -> dict[str, object]:
    if type(raw) is not bytes:
        raise ValueError("provider configuration must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("provider configuration is not valid TOML") from None
    if type(document) is not dict:
        raise ValueError("provider configuration must be a table")
    _require_top_level(document)
    return document


def _require_top_level(document: dict[str, object]) -> None:
    actual = set(document)
    _require_top_level_presence(_TOP_LEVEL_FIELDS - actual)
    _require_top_level_absence(actual - _TOP_LEVEL_FIELDS)
    if document["schema_id"] != _SCHEMA_ID:
        raise ValueError("provider configuration schema_id is not supported")


def _require_top_level_presence(missing: set[str]) -> None:
    if not missing:
        return
    rendered = ", ".join(
        name if name == "schema_id" else f"[{name}]" for name in sorted(missing)
    )
    noun = "entry" if len(missing) == 1 else "entries"
    raise ValueError(
        f"provider configuration is missing required top-level {noun}: {rendered}"
    )


def _require_top_level_absence(unexpected: set[str]) -> None:
    if not unexpected:
        return
    noun = "entry" if len(unexpected) == 1 else "entries"
    raise ValueError(
        f"provider configuration contains {len(unexpected)} unexpected "
        f"top-level {noun}"
    )


def _tables(document: dict[str, object]) -> dict[str, _ConfigTable]:
    return {
        name: _table(document, name, required, optional)
        for name, required, optional in _TABLE_SCHEMAS
    }


def _table(
    document: dict[str, object],
    name: str,
    required: frozenset[str],
    optional: frozenset[str],
) -> _ConfigTable:
    value = document[name]
    if type(value) is not dict:
        raise ValueError(f"provider configuration [{name}] must be a table")
    _require_table_fields(name, value, required, optional)
    return value


def _require_table_fields(
    name: str,
    value: _ConfigTable,
    required: frozenset[str],
    optional: frozenset[str],
) -> None:
    actual = set(value)
    missing = required - actual
    if missing:
        _raise_missing_table_fields(name, missing)
    unexpected = actual - required - optional
    if unexpected:
        noun = "field" if len(unexpected) == 1 else "fields"
        raise ValueError(
            f"provider configuration [{name}] contains {len(unexpected)} "
            f"unexpected {noun}"
        )


def _raise_missing_table_fields(name: str, missing: set[str]) -> None:
    rendered = ", ".join(sorted(missing))
    noun = "field" if len(missing) == 1 else "fields"
    raise ValueError(
        f"provider configuration [{name}] is missing required {noun}: {rendered}"
    )


def _runner_startup(runner: _ConfigTable) -> float:
    timeout = _timeout(runner["startup_timeout_seconds"], "runner startup timeout")
    # Translate the E01-owned cap into the deployed document's stable wording.
    if timeout > E01_MAX_RUNNER_STARTUP_SECONDS:
        raise ValueError(
            "provider configuration runner startup timeout exceeds its "
            "provider maximum"
        )
    return timeout


def _server_a_ca(server_a: _ConfigTable) -> Path | None:
    return _optional_path(
        server_a.get("tls_ca_certificate_path"),
        "server_a TLS CA certificate path",
    )


def _e01_values(
    tables: dict[str, _ConfigTable],
    runner_startup: float,
) -> _E01PolicyFields:
    runner = tables["runner"]
    interpreter = tables["interpreter"]
    runner_request = _timeout(
        runner["request_timeout_seconds"], "runner request timeout"
    )
    request = _timeout(
        interpreter["request_timeout_seconds"], "interpreter request timeout"
    )
    turn = _timeout(
        interpreter["turn_timeout_seconds"], "interpreter turn timeout"
    )
    interpretation = _timeout(
        interpreter["interpretation_timeout_seconds"], "interpretation timeout"
    )
    # Parse scalar syntax now, but delay E01's relational checks until after
    # generic policy and deployment validation to preserve v1 error precedence.
    return _E01PolicyFields(
        runner_startup=runner_startup,
        runner_request=runner_request,
        interpreter_request=request,
        interpreter_turn=turn,
        interpretation=interpretation,
    )


def _typed_e01_binding(fields: _E01PolicyFields) -> E01BindingConfig:
    try:
        runner = E01RunnerPolicy(
            startup_timeout_seconds=fields.runner_startup,
            request_timeout_seconds=fields.runner_request,
        )
        call_policy = OpenAIChatCallPolicy(
            request_timeout_seconds=fields.interpreter_request,
            turn_timeout_seconds=fields.interpreter_turn,
        )
        interpreter = E01InterpreterPolicy(
            call_policy=call_policy,
            interpretation_timeout_seconds=fields.interpretation,
        )
        return E01BindingConfig(runner=runner, interpreter=interpreter)
    except ValueError:
        raise ValueError("provider configuration E01 policy is invalid") from None


def _shared_policy(
    tables: dict[str, _ConfigTable],
    ca_path: Path | None,
) -> ProviderSharedPolicy:
    server_a = tables["server_a"]
    shutdown = tables["shutdown"]
    try:
        return ProviderSharedPolicy(  # type: ignore[arg-type]
            server_a_origin=server_a["origin"],
            server_a_http_io_timeout_seconds=server_a["http_io_timeout_seconds"],
            server_a_tls_ca_certificate_path=ca_path,
            shutdown_drain_timeout_seconds=shutdown["drain_timeout_seconds"],
        )
    except (TypeError, ValueError) as error:
        raise ValueError(str(error)) from None


def _lane_policy(tables: dict[str, _ConfigTable]) -> CapabilityLanePolicy:
    generation = tables["run_generation"]
    feed = tables["feed"]
    observation = tables["attempt_observation"]
    retry = tables["analysis_unavailable"]
    try:
        return CapabilityLanePolicy(  # type: ignore[arg-type]
            generation_id=generation["id"],
            not_before=generation["not_before"],
            not_after=generation.get("not_after"),
            feed_page_size=feed["page_size"],
            feed_maximum_pages=feed["maximum_pages"],
            operational_poll_interval_seconds=feed["poll_interval_seconds"],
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
    except (TypeError, ValueError) as error:
        raise ValueError(str(error)) from None


def _execution_plan(
    product_id: str,
    decoded: DecodedDefaultConfigV1,
) -> ProviderExecutionPlan:
    spec = CapabilityLaneSpec(
        definition=E01_CAPABILITY,
        policy=decoded.lane,
        prepare_binding=partial(prepare_e01_binding, decoded.e01_binding),
    )
    return ProviderExecutionPlan(
        product_id=product_id,
        config_schema_id=_SCHEMA_ID,
        shared=decoded.shared,
        lanes=(spec,),
    )


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"provider configuration {name} is invalid")
    return value


def _optional_path(value: object, name: str) -> Path | None:
    if value is None:
        return None
    return Path(_text(value, name))


def _timeout(value: object, name: str) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"provider configuration {name} is invalid")
    try:
        valid = math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"provider configuration {name} is invalid")
    return float(value)
