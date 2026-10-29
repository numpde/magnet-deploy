"""Parse the independently versioned E01 provider-binding policy."""

from __future__ import annotations

import tomllib

from magnet_provider.analysis_implementation import require_scientific_retry

from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import (
    E01BindingConfig,
    E01InterpreterPolicy,
    E01RunnerPolicy,
)


SCHEMA_ID = "magnet.provider.binding.e01.config.v2"
# The closed document contains only one schema ID and five numeric policy values.
MAXIMUM_DOCUMENT_BYTES = 8 * 1024
_TOP_LEVEL = frozenset({"schema_id", "runner", "interpreter", "scientific_retry"})
_RUNNER_FIELDS = frozenset({"startup_timeout_seconds", "request_timeout_seconds"})
_INTERPRETER_FIELDS = frozenset(
    {
        "request_timeout_seconds",
        "turn_timeout_seconds",
        "interpretation_timeout_seconds",
    }
)


def parse_e01_binding_config_v2(raw: bytes, /) -> E01BindingConfig:
    document = _document(raw)
    max_retries = require_scientific_retry(document["scientific_retry"])
    runner, interpreter = _policy_tables(document)
    return _binding_config(runner=runner, interpreter=interpreter, max_retries=max_retries)


def _document(raw: bytes) -> dict[str, object]:
    if type(raw) is not bytes:
        raise ValueError("binding configuration must be bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ValueError("binding configuration is not valid TOML") from None
    _require_fields(document, _TOP_LEVEL)
    if document["schema_id"] != SCHEMA_ID:
        raise ValueError("binding configuration schema_id is not supported")
    return document


def _policy_tables(
    document: dict[str, object],
) -> tuple[dict[str, object], dict[str, object]]:
    return (
        _table(document, "runner", _RUNNER_FIELDS),
        _table(document, "interpreter", _INTERPRETER_FIELDS),
    )


def _binding_config(
    *,
    runner: dict[str, object],
    interpreter: dict[str, object],
    max_retries: int,
) -> E01BindingConfig:
    return E01BindingConfig(
        max_retries=max_retries,
        runner=_runner_policy(runner),
        interpreter=_interpreter_policy(interpreter),
    )


def _runner_policy(runner: dict[str, object]) -> E01RunnerPolicy:
    return E01RunnerPolicy(
        startup_timeout_seconds=(
            runner["startup_timeout_seconds"]
        ),
        request_timeout_seconds=(
            runner["request_timeout_seconds"]
        ),
    )


def _interpreter_policy(
    interpreter: dict[str, object],
) -> E01InterpreterPolicy:
    call_policy = OpenAIChatCallPolicy(
        request_timeout_seconds=(
            interpreter["request_timeout_seconds"]
        ),
        turn_timeout_seconds=(
            interpreter["turn_timeout_seconds"]
        ),
    )
    return E01InterpreterPolicy(
        call_policy=call_policy,
        interpretation_timeout_seconds=(
            interpreter["interpretation_timeout_seconds"]
        ),
    )


def _table(
    document: dict[str, object],
    name: str,
    fields: frozenset[str],
) -> dict[str, object]:
    value = document[name]
    if type(value) is not dict:
        raise ValueError(f"binding configuration [{name}] must be a table")
    _require_fields(value, fields)
    return value


def _require_fields(value: dict[str, object], expected: frozenset[str]) -> None:
    if set(value) != expected:
        raise ValueError("binding configuration has invalid fields")
