"""Parse the provider process's persisted startup documents.

The process root owns paths, file access, adapters, and lifetime. This module
owns only the exact operator-document formats, so production startup and
preflight share one interpretation without coupling parsing to model policy,
polling, or shutdown.
"""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass
from datetime import UTC, datetime
import math
from pathlib import Path
import tomllib

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_der_public_key,
    load_pem_private_key,
)

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.protocol_values import MAX_JOB_FEED_PAGE_ITEMS


_MAX_RUNNER_STARTUP_SECONDS = 45
PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES = 16 * 1024
_CONFIG_SCHEMA_ID = "magnet.provider.process.config.v1"
_CREDENTIAL_SCHEMA_ID = "nmr.provider.private_signing_credential.v1"
_CREDENTIAL_BINDINGS = frozenset(
    {
        ("dev", "provider:dev", "credential:dev-dev-ed25519"),
        ("dev-local", "provider:dev", "credential:dev-local-dev-ed25519"),
        ("run", "provider:fw-a", "credential:run-fw-a-ed25519"),
        ("run", "provider:proart-a", "credential:run-proart-a-ed25519"),
    }
)
_CONFIG_TABLES = frozenset(
    {
        "server_a",
        "attempt_observation",
        "run_generation",
        "feed",
        "runner",
        "interpreter",
        "analysis_unavailable",
        "shutdown",
    }
)
_CONFIG_FIELDS = _CONFIG_TABLES | {"schema_id"}
_CREDENTIAL_FIELDS = frozenset(
    {
        "schema_id",
        "profile",
        "principal_ref",
        "credential_ref",
        "algorithm",
        "public_key_spki_der_b64",
        "private_key_pkcs8_pem",
    }
)


@dataclass(frozen=True, slots=True)
class ProviderSharedConfig:
    server_a_origin: str
    server_a_http_io_timeout_seconds: float
    maximum_cancellation_observation_gap_seconds: float
    server_a_tls_ca_certificate_path: Path | None
    feed_page_size: int
    feed_maximum_pages: int
    poll_interval_seconds: float
    shutdown_drain_timeout_seconds: float


@dataclass(frozen=True, slots=True)
class CapabilityProcessConfig:
    # DESIGN-SMELL: This generic value still prescribes runner and OpenAI-style
    # interpreter fields instead of accepting capability-owned configuration.
    generation_id: str
    not_before: datetime
    not_after: datetime | None
    runner_startup_timeout_seconds: float
    runner_request_timeout_seconds: float
    interpreter_request_timeout_seconds: float
    interpreter_turn_timeout_seconds: float
    interpretation_timeout_seconds: float
    analysis_unavailable_initial_retry_interval_seconds: float
    analysis_unavailable_maximum_retry_interval_seconds: float


@dataclass(frozen=True, slots=True)
class ProviderProcessConfig:
    """Internal grouping of the byte-compatible singleton v1 document."""

    # DESIGN-SMELL: V1 still carries one anonymous capability configuration;
    # the grouping does not yet bind a keyed external table to the product.
    shared: ProviderSharedConfig
    capability: CapabilityProcessConfig


@dataclass(frozen=True, slots=True)
class ProviderSigningCredential:
    profile: str
    provider_ref: str
    credential_ref: str
    private_key: Ed25519PrivateKey


def parse_provider_process_config(
    raw: bytes,
    *,
    maximum_shutdown_drain_seconds: float,
) -> ProviderProcessConfig:
    """Parse the closed operator policy without ambient defaults."""

    if type(raw) is not bytes:
        raise ValueError("provider configuration must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("provider configuration is not valid TOML") from None
    if type(document) is not dict:
        raise ValueError("provider configuration must be a table")
    actual_fields = set(document)
    missing_fields = _CONFIG_FIELDS - actual_fields
    if missing_fields:
        rendered = ", ".join(
            name if name == "schema_id" else f"[{name}]"
            for name in sorted(missing_fields)
        )
        noun = "entry" if len(missing_fields) == 1 else "entries"
        raise ValueError(
            f"provider configuration is missing required top-level {noun}: "
            f"{rendered}"
        )
    unexpected_count = len(actual_fields - _CONFIG_FIELDS)
    if unexpected_count:
        noun = "entry" if unexpected_count == 1 else "entries"
        raise ValueError(
            f"provider configuration contains {unexpected_count} unexpected "
            f"top-level {noun}"
        )
    if document["schema_id"] != _CONFIG_SCHEMA_ID:
        raise ValueError("provider configuration schema_id is not supported")
    server_a = _table(
        document,
        "server_a",
        {"origin", "http_io_timeout_seconds"},
        optional_fields=frozenset({"tls_ca_certificate_path"}),
    )
    attempt_observation = _table(
        document,
        "attempt_observation",
        {"maximum_gap_seconds"},
    )
    generation = _table(
        document,
        "run_generation",
        {"id", "not_before"},
        optional_fields=frozenset({"not_after"}),
    )
    feed = _table(
        document,
        "feed",
        {"page_size", "maximum_pages", "poll_interval_seconds"},
    )
    runner = _table(
        document,
        "runner",
        {"startup_timeout_seconds", "request_timeout_seconds"},
    )
    interpreter = _table(
        document,
        "interpreter",
        {
            "request_timeout_seconds",
            "turn_timeout_seconds",
            "interpretation_timeout_seconds",
        },
    )
    analysis_unavailable = _table(
        document,
        "analysis_unavailable",
        {
            "initial_retry_interval_seconds",
            "maximum_retry_interval_seconds",
        },
    )
    shutdown = _table(document, "shutdown", {"drain_timeout_seconds"})
    not_before = _utc_datetime(generation["not_before"], "not_before")
    not_after_value = generation.get("not_after")
    not_after = (
        None
        if not_after_value is None
        else _utc_datetime(not_after_value, "not_after")
    )
    page_size = _positive_int(feed["page_size"], "page_size")
    if page_size > MAX_JOB_FEED_PAGE_ITEMS:
        raise ValueError("page_size exceeds the provider feed contract")
    shutdown_drain_timeout_seconds = _timeout(
        shutdown["drain_timeout_seconds"],
        "shutdown drain timeout",
    )
    if shutdown_drain_timeout_seconds > maximum_shutdown_drain_seconds:
        raise ValueError(
            "provider configuration shutdown drain exceeds its deployment maximum"
        )
    runner_startup_timeout_seconds = _timeout(
        runner["startup_timeout_seconds"],
        "runner startup timeout",
    )
    if runner_startup_timeout_seconds > _MAX_RUNNER_STARTUP_SECONDS:
        raise ValueError(
            "provider configuration runner startup timeout exceeds its "
            "provider maximum"
        )
    analysis_unavailable_initial_retry_interval_seconds = _timeout(
        analysis_unavailable["initial_retry_interval_seconds"],
        "analysis-unavailable initial retry interval",
    )
    analysis_unavailable_maximum_retry_interval_seconds = _timeout(
        analysis_unavailable["maximum_retry_interval_seconds"],
        "analysis-unavailable maximum retry interval",
    )
    if (
        analysis_unavailable_maximum_retry_interval_seconds
        < analysis_unavailable_initial_retry_interval_seconds
    ):
        raise ValueError(
            "analysis-unavailable maximum retry interval must not be below "
            "its initial interval"
        )
    server_a_origin = _text(server_a["origin"], "origin")
    server_a_timeout = _timeout(
        server_a["http_io_timeout_seconds"], "server_a timeout"
    )
    observation_gap = _timeout(
        attempt_observation["maximum_gap_seconds"],
        "maximum cancellation observation gap",
    )
    server_a_ca = _optional_absolute_path(
        server_a.get("tls_ca_certificate_path"),
        "server_a TLS CA certificate path",
    )
    generation_id = _text(generation["id"], "generation id")
    feed_maximum_pages = _positive_int(feed["maximum_pages"], "maximum_pages")
    poll_interval = _timeout(feed["poll_interval_seconds"], "poll interval")
    runner_request_timeout = _timeout(
        runner["request_timeout_seconds"], "runner request timeout"
    )
    interpreter_request_timeout = _timeout(
        interpreter["request_timeout_seconds"], "interpreter request timeout"
    )
    interpreter_turn_timeout = _timeout(
        interpreter["turn_timeout_seconds"], "interpreter turn timeout"
    )
    interpretation_timeout = _timeout(
        interpreter["interpretation_timeout_seconds"], "interpretation timeout"
    )
    shared_config = ProviderSharedConfig(
        server_a_origin=server_a_origin,
        server_a_http_io_timeout_seconds=server_a_timeout,
        maximum_cancellation_observation_gap_seconds=observation_gap,
        server_a_tls_ca_certificate_path=server_a_ca,
        feed_page_size=page_size,
        feed_maximum_pages=feed_maximum_pages,
        poll_interval_seconds=poll_interval,
        shutdown_drain_timeout_seconds=shutdown_drain_timeout_seconds,
    )
    capability_config = CapabilityProcessConfig(
        generation_id=generation_id,
        not_before=not_before,
        not_after=not_after,
        runner_startup_timeout_seconds=runner_startup_timeout_seconds,
        runner_request_timeout_seconds=runner_request_timeout,
        interpreter_request_timeout_seconds=interpreter_request_timeout,
        interpreter_turn_timeout_seconds=interpreter_turn_timeout,
        interpretation_timeout_seconds=interpretation_timeout,
        analysis_unavailable_initial_retry_interval_seconds=(
            analysis_unavailable_initial_retry_interval_seconds
        ),
        analysis_unavailable_maximum_retry_interval_seconds=(
            analysis_unavailable_maximum_retry_interval_seconds
        ),
    )
    return ProviderProcessConfig(shared=shared_config, capability=capability_config)


def parse_provider_signing_credential(raw: bytes) -> ProviderSigningCredential:
    """Return identity and private key only after cryptographic coherence."""

    if type(raw) is not bytes:
        raise ValueError("signing credential must be bytes")
    if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
        raise ValueError("signing credential must end with one newline")
    try:
        document = parse_canonical_json_bytes(raw[:-1])
    except CanonicalJsonDecodeError:
        raise ValueError("signing credential is not canonical JSON") from None
    if type(document) is not dict or set(document) != _CREDENTIAL_FIELDS:
        raise ValueError("signing credential has an invalid shape")
    profile = document["profile"]
    provider_ref = document["principal_ref"]
    credential_ref = document["credential_ref"]
    if any(
        type(value) is not str
        for value in (profile, provider_ref, credential_ref)
    ):
        raise ValueError("signing credential identity has an invalid type")
    binding = (profile, provider_ref, credential_ref)
    if (
        document["schema_id"] != _CREDENTIAL_SCHEMA_ID
        or document["algorithm"] != "ed25519"
        or binding not in _CREDENTIAL_BINDINGS
    ):
        raise ValueError("signing credential identity is not supported")
    encoded_public_key = document["public_key_spki_der_b64"]
    private_key_text = document["private_key_pkcs8_pem"]
    if type(encoded_public_key) is not str or type(private_key_text) is not str:
        raise ValueError("signing credential key material has an invalid type")
    try:
        public_der = b64decode(encoded_public_key, validate=True)
        if b64encode(public_der).decode("ascii") != encoded_public_key:
            raise ValueError
        public_key = load_der_public_key(public_der)
        private_key = load_pem_private_key(
            private_key_text.encode("ascii"),
            password=None,
        )
    except (TypeError, UnicodeError, UnsupportedAlgorithm, ValueError):
        raise ValueError("signing credential key material is invalid") from None
    if not isinstance(public_key, Ed25519PublicKey) or not isinstance(
        private_key,
        Ed25519PrivateKey,
    ):
        raise ValueError("signing credential must contain Ed25519 keys")
    if private_key.public_key().public_bytes(
        Encoding.DER,
        PublicFormat.SubjectPublicKeyInfo,
    ) != public_der:
        raise ValueError("signing credential keys do not match")
    return ProviderSigningCredential(
        profile=profile,
        provider_ref=provider_ref,
        credential_ref=credential_ref,
        private_key=private_key,
    )


def _table(
    document: dict[str, object],
    name: str,
    fields: set[str],
    *,
    optional_fields: frozenset[str] = frozenset(),
) -> dict[str, object]:
    value = document[name]
    if type(value) is not dict:
        raise ValueError(f"provider configuration [{name}] must be a table")
    actual_fields = set(value)
    missing_fields = fields - actual_fields
    if missing_fields:
        rendered = ", ".join(sorted(missing_fields))
        noun = "field" if len(missing_fields) == 1 else "fields"
        raise ValueError(
            f"provider configuration [{name}] is missing required {noun}: "
            f"{rendered}"
        )
    unexpected_count = len(actual_fields - fields - optional_fields)
    if unexpected_count:
        noun = "field" if unexpected_count == 1 else "fields"
        raise ValueError(
            f"provider configuration [{name}] contains {unexpected_count} "
            f"unexpected {noun}"
        )
    return value


def _text(value: object, name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"provider configuration {name} is invalid")
    return value


def _optional_absolute_path(value: object, name: str) -> Path | None:
    if value is None:
        return None
    path = Path(_text(value, name))
    if not path.is_absolute():
        raise ValueError(f"provider configuration {name} must be absolute")
    return path


def _positive_int(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"provider configuration {name} is invalid")
    return value


def _timeout(value: object, name: str) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"provider configuration {name} is invalid")
    return float(value)


def _utc_datetime(value: object, name: str) -> datetime:
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise ValueError(f"provider configuration {name} must be UTC")
    return value
