"""Parse the independently versioned provider-binding policy."""

from __future__ import annotations

import tomllib

from magnet_provider.analysis_implementation import require_scientific_retry

from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider_bindings.e_02_ch_nmrexp.binding_policy import (
    BindingConfig,
    InterpreterPolicy,
    RunnerPolicy,
)


SCHEMA_ID = "magnet.provider.binding.e02.config.v2"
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


def parse_binding_config_v2(raw: bytes, /) -> BindingConfig:
    document = _document(raw)
    max_retries = require_scientific_retry(document["scientific_retry"])
    runner = _table(document, "runner", _RUNNER_FIELDS)
    interpreter = _table(document, "interpreter", _INTERPRETER_FIELDS)
    return BindingConfig(
        max_retries=max_retries,
        runner=RunnerPolicy(
            startup_timeout_seconds=runner["startup_timeout_seconds"],
            request_timeout_seconds=runner["request_timeout_seconds"],
        ),
        interpreter=InterpreterPolicy(
            call_policy=OpenAIChatCallPolicy(
                request_timeout_seconds=interpreter["request_timeout_seconds"],
                turn_timeout_seconds=interpreter["turn_timeout_seconds"],
            ),
            interpretation_timeout_seconds=(
                interpreter["interpretation_timeout_seconds"]
            ),
        ),
    )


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
