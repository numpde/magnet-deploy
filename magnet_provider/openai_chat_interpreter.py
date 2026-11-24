"""Bind product tools and turns to the SDK's owned Chat Completions carrier.

Endpoint configuration, scientific tools and product turn normalization live
here. The SDK owns HTTPS exchanges, completion envelopes and I/O retirement;
interpreter.py retains scientific admission, bounded repair and fallback.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import tomllib
from types import MappingProxyType
from typing import Never
from provider_core.api_config import https_trust
from provider_core.chat import ChatEndpointSpec
from provider_core.result_verbosity import ResultVerbosity
from provider_core.task_boundary import contain_task_exit
from magnet_provider.interpreter import (
    MAX_INTERPRETER_ENDPOINTS, InterpreterTool, require_interpreter_endpoint_identity,
)
from magnet_provider.local_input import (
    LocalInputFailureReason, LocalInputSnapshotError,
    read_ordered_files_with_references,
)

_MAX_CONFIG_BYTES = 64 * 1024
_MAX_CONFIG_DIRECTORY_ENTRIES = 32
# Deliberate transport resource budgets, independent of scientific input limits.
_MAX_REQUEST_BYTES = 8 * 1024 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
_RETIREMENT_SECONDS = 5
_REQUIRED_CONFIG_FIELDS = {"url", "key_file", "model"}
_OPTIONAL_CONFIG_FIELDS = {"reasoning_effort", "ca_file"}
_REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
# Keep Magnet's interpretation bounds when upgrading from the SDK's former policy.
INTERPRETATION_LIMITS = MappingProxyType({
    "end_model_visit_after_turns": 12,
    "end_model_visit_after_rejections": 3,
    "total_http_attempts_per_turn": 2,
    "connection_timeout_seconds": 10,
    "retain_history_up_to_bytes": 1024 * 1024,
    "retain_history_up_to_records": 48,
})


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenAIChatEndpointSpec:
    """One admitted SDK endpoint paired with its explicitly captured TLS trust."""

    endpoint: ChatEndpointSpec
    trust: object = field(repr=False)


class OpenAIChatEndpoints:
    """Retain each independent SDK exchange owner for runtime retirement."""

    def __init__(self, specs, tools, secrets):
        from provider_core.chat import ChatEndpointFactory
        from provider_core.interpreter import ProseService

        self._specs = tuple(specs)
        self._prose_services = tuple(ProseService(ChatEndpointFactory(
            spec=spec.endpoint, trust=spec.trust,
            retirement_seconds=_RETIREMENT_SECONDS,
            request_bytes=_MAX_REQUEST_BYTES, response_bytes=_MAX_RESPONSE_BYTES,
        )) for spec in self._specs)
        self.tools = tools
        self.secrets = secrets
        self._interpretations = set()
        self._stopping = False

    @property
    def identities(self):
        return tuple((spec.endpoint.configuration_id, spec.endpoint.model) for spec in self._specs)

    @property
    def retry_seconds(self):
        """Keep prose-dependent Jobs unstarted while every service asks to wait."""
        return min(service.retry_seconds for service in self._prose_services)

    def new_interpretation(self, *, timeout_seconds):
        from provider_core.interpreter import Interpreter

        if self._stopping:
            raise RuntimeError("Cannot start interpretation: the analysis runtime is stopping.")

        owner = Interpreter(self._prose_services,
                            interpretation_budget_seconds=timeout_seconds,
                            reject_combined_messages_and_tools_over_bytes=min(service.context_bytes for service in self._prose_services),
                            **INTERPRETATION_LIMITS,
                            secrets=self.secrets)
        self._interpretations.add(owner)
        return owner

    def release_interpretation(self, owner, run_task):
        if not run_task.done() or not owner.retirement_confirmed:
            raise RuntimeError("Cannot release interpretation: its run task or endpoint cleanup is still active.")
        self._interpretations.discard(owner)

    async def retire(self):
        self._stopping = True
        operations = [owner.retire for owner in self._interpretations]
        results = await asyncio.gather(*(contain_task_exit(operation) for operation in operations), return_exceptions=True)
        failures = [error for error in results if isinstance(error, BaseException)]
        if failures:
            raise BaseExceptionGroup("Interpreter endpoint retirement failed.", failures)


def load_openai_chat_endpoint_specs(
    directory: str | Path, /,
) -> tuple[OpenAIChatEndpointSpec, ...]:
    raw_configs, references = _snapshot_endpoint_configs(Path(directory))
    if not raw_configs:
        raise ValueError("interpreter configuration directory has no TOML files")
    specs = tuple(_parse_config(name, raw, references) for name, raw in raw_configs)
    ids = [spec.endpoint.configuration_id for spec in specs]
    if len(set(ids)) != len(ids):
        raise ValueError("interpreter configuration IDs must be unique")
    return specs


def bind_openai_chat_endpoints(
    specs, /, *, submit_interpretation_description,
    submit_interpretation_value_schema, submit_interpretation_strict,
    report_interpretation_problem_description,
) -> OpenAIChatEndpoints:
    tools = _interpreter_tools(
        submit_interpretation_description=submit_interpretation_description,
        submit_interpretation_value_schema=submit_interpretation_value_schema,
        submit_interpretation_strict=submit_interpretation_strict,
        report_interpretation_problem_description=report_interpretation_problem_description,
    )
    secrets = tuple(spec.endpoint.api_key for spec in specs)
    return OpenAIChatEndpoints(specs, tools, secrets)


def _snapshot_endpoint_configs(directory: Path):
    try:
        def references(selected):
            requested = {}
            for _name, raw in selected:
                document = _parse_config_document(raw)
                key = _reference(document["key_file"])
                requested[key] = min(requested.get(key, _MAX_CONFIG_BYTES), _MAX_CONFIG_BYTES)
                if "ca_file" in document:
                    ca = _reference(document["ca_file"])
                    requested[ca] = min(requested.get(ca, 1024 * 1024), 1024 * 1024)
            return requested

        return read_ordered_files_with_references(
            directory,
            filename_suffix=".toml",
            maximum_directory_entries=_MAX_CONFIG_DIRECTORY_ENTRIES,
            maximum_files=MAX_INTERPRETER_ENDPOINTS,
            maximum_file_bytes=_MAX_CONFIG_BYTES,
            references=references,
        )
    except LocalInputSnapshotError as error:
        _raise_config_snapshot_error(error.reason)


def _interpreter_tools(
    *,
    submit_interpretation_description: str,
    submit_interpretation_value_schema: dict[str, object],
    submit_interpretation_strict: bool,
    report_interpretation_problem_description: str,
) -> tuple[dict[str, object], dict[str, object]]:
    if type(submit_interpretation_strict) is not bool:
        raise TypeError("submit_interpretation_strict must be a boolean")
    for name, description in (
        ("submit_interpretation_description", submit_interpretation_description),
        ("report_interpretation_problem_description", report_interpretation_problem_description),
    ):
        if type(description) is not str or not description.strip():
            raise ValueError(f"{name} must be non-empty text")
    if type(submit_interpretation_value_schema) is not dict:
        raise TypeError(
            "submit_interpretation_value_schema must be an object"
        )
    try:
        encoded_schema = json.dumps(
            submit_interpretation_value_schema,
            allow_nan=False,
            ensure_ascii=False,
        ).encode("utf-8")
        value_schema = json.loads(encoded_schema)
    except (RecursionError, TypeError, UnicodeError, ValueError):
        raise ValueError(
            "submit_interpretation_value_schema must contain valid JSON"
        ) from None
    return (
        {
            "type": "function",
            "function": {
                "name": InterpreterTool.SUBMIT_INTERPRETATION,
                "strict": submit_interpretation_strict,
                "description": submit_interpretation_description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "value": value_schema,
                        "verbosity": {
                            "type": "string",
                            "enum": [level.value for level in ResultVerbosity],
                            "description": "Requested result detail: low, medium, or max. Use medium unless the source explicitly requests another level.",
                        },
                    },
                    "required": ["value", "verbosity"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": InterpreterTool.REPORT_INTERPRETATION_PROBLEM,
                "strict": True,
                "description": report_interpretation_problem_description,
                "parameters": {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                    "additionalProperties": False,
                },
            },
        },
    )


def _raise_config_snapshot_error(reason: LocalInputFailureReason) -> Never:
    if reason is LocalInputFailureReason.TOO_MANY_SELECTED_FILES:
        raise ValueError(
            f"at most {MAX_INTERPRETER_ENDPOINTS} interpreter endpoints are supported"
        ) from None
    if reason is LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES:
        raise ValueError(
            "interpreter configuration directory has too many entries"
        ) from None
    if reason is LocalInputFailureReason.INVALID_SELECTED_FILE:
        raise ValueError("invalid interpreter endpoint configuration") from None
    raise ValueError("interpreter configuration directory is unreadable") from None


def _reference(value):
    if (type(value) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", value) is None
            or value.endswith(".toml")):
        raise ValueError("Cannot load interpreter endpoint: key and CA references must name sibling files.")
    return value


def _parse_config(name, raw, references) -> OpenAIChatEndpointSpec:
    document = _parse_config_document(raw)
    configuration_id = name.removesuffix(".toml")
    require_interpreter_endpoint_identity(configuration_id=configuration_id, model=document["model"])
    reasoning = document.get("reasoning_effort")
    _require_reasoning_effort(reasoning)
    try:
        api_key = references[_reference(document["key_file"])].decode("utf-8", errors="strict").removesuffix("\n")
    except UnicodeError:
        raise ValueError("Cannot load interpreter endpoint: its key file must contain UTF-8 text.") from None
    endpoint = ChatEndpointSpec(
        configuration_id=configuration_id, model=document["model"],
        url=document["url"], api_key=api_key,
        reasoning_effort=reasoning,
    )
    ca = references[_reference(document["ca_file"])] if "ca_file" in document else None
    trust = https_trust(ca, label="interpreter endpoint")
    return OpenAIChatEndpointSpec(endpoint=endpoint, trust=trust)


def _parse_config_document(raw: bytes) -> dict[str, object]:
    try:
        document = tomllib.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ValueError("invalid interpreter endpoint configuration") from None
    fields = set(document)
    if (
        not _REQUIRED_CONFIG_FIELDS.issubset(fields)
        or not fields.issubset(_REQUIRED_CONFIG_FIELDS | _OPTIONAL_CONFIG_FIELDS)
    ):
        raise ValueError("invalid interpreter endpoint configuration fields")
    return document


def _require_reasoning_effort(value: object) -> None:
    if value is not None and (
        type(value) is not str or value not in _REASONING_EFFORTS
    ):
        raise ValueError("invalid interpreter reasoning effort")
