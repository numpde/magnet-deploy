"""Bind product tools and turns to the SDK's owned Chat Completions carrier.

Endpoint configuration, scientific tools and product turn normalization live
here. The SDK owns HTTPS exchanges, completion envelopes and I/O retirement;
interpreter.py retains scientific admission, bounded repair and fallback.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import tomllib
from typing import Never
from urllib.parse import urlsplit, urlunsplit
import httpx
from provider_core.api_config import HttpsSettings, https_settings
from provider_core.chat import ChatEndpoint, ChatEndpointSpec, ChatFailed
from provider_core.diagnostics import failure_evidence
from provider_core.transport import ExchangeFailed, response_request_id
from magnet_provider.result_verbosity import ResultVerbosity
from magnet_provider.diagnostic_text import diagnostic_text
from magnet_provider.interpreter import (
    MAX_INTERPRETER_ENDPOINTS, InterpreterEndpoint, InterpreterPrompt,
    InterpreterTool, InterpreterToolInvocation, InterpreterTransportError,
    InterpreterRetirementError, InterpreterTurn, require_interpreter_endpoint_identity,
)
from magnet_provider.local_input import (
    LocalInputFailureReason, LocalInputSnapshotError,
    read_bounded_regular_file, read_ordered_bounded_regular_files,
)

_MAX_CONFIG_BYTES = 64 * 1024
_MAX_CONFIG_DIRECTORY_ENTRIES = 32
# Deliberate transport resource budgets, independent of scientific input limits.
_MAX_REQUEST_BYTES = 8 * 1024 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
_RETIREMENT_SECONDS = 5
_REQUIRED_CONFIG_FIELDS = {"id", "base_url", "api_key", "model"}
_OPTIONAL_CONFIG_FIELDS = {"reasoning_effort", "ca_file"}
_REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenAIChatEndpointSpec:
    """One admitted SDK endpoint paired with its explicitly captured TLS trust."""

    endpoint: ChatEndpointSpec
    http: HttpsSettings = field(repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class OpenAIChatCallPolicy:
    request_timeout_seconds: float
    turn_timeout_seconds: float

    def __post_init__(self):
        request = _require_timeout(self.request_timeout_seconds, "request_timeout_seconds")
        turn = _require_timeout(self.turn_timeout_seconds, "turn_timeout_seconds")
        if turn < request:
            raise ValueError("turn_timeout_seconds must cover one request deadline")
        object.__setattr__(self, "request_timeout_seconds", request)
        object.__setattr__(self, "turn_timeout_seconds", turn)


def _chat_diagnostic(error, *, secrets):
    """Select carrier facts, excluding arbitrary model-error text and payloads."""
    def details(current, _text, _window):
        if type(current) is ChatFailed:
            result = {"message": str(current), "reason": current.reason}
            if current.response is not None:
                result.update(status=current.response.status,
                              request_id=response_request_id(current.response.headers))
            return result
        if type(current) is ExchangeFailed:
            result = {"message": str(current)}
            if current.response_head is not None:
                result.update(status=current.response_head.status,
                              request_id=response_request_id(current.response_head.headers))
            return result
        return {}
    return diagnostic_text(json.dumps(failure_evidence(
        error, secrets=secrets, describe_owner=details,
    ), ensure_ascii=True), secrets=secrets, maximum_chars=4096)


class OpenAIChatEndpoints:
    """Retain each independent SDK exchange owner for runtime retirement."""

    def __init__(self, calls):
        self._calls = tuple(calls)
        self.endpoints = tuple(InterpreterEndpoint(
            call.endpoint.spec.configuration_id, call.endpoint.spec.model, call,
        ) for call in self._calls)

    async def retire(self):
        for call in self._calls:
            call.stop()
        results = await asyncio.gather(*(call.retire() for call in self._calls), return_exceptions=True)
        failures = [error for error in results if isinstance(error, BaseException)]
        if failures:
            raise BaseExceptionGroup("Interpreter endpoint retirement failed.", failures)


class _OpenAIChatCall:
    def __init__(self, endpoint, policy, tools, secrets):
        self.endpoint, self._policy, self._tools, self._secrets = endpoint, policy, tools, secrets
        self._stopping = False

    def stop(self):
        self._stopping = True

    async def retire(self):
        try:
            await self.endpoint.retire()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise InterpreterRetirementError(_chat_diagnostic(error, secrets=self._secrets)) from error

    async def __call__(self, prompt: InterpreterPrompt) -> InterpreterTurn:
        if self._stopping:
            raise asyncio.CancelledError("Interpreter runtime is closing; no new request was sent.")
        try:
            async with asyncio.timeout(self._policy.turn_timeout_seconds):
                try:
                    message = await self.endpoint.complete(prompt, self._tools)
                except asyncio.CancelledError as interruption:
                    try:
                        await self.retire()
                    except BaseException as cleanup:
                        failure = BaseExceptionGroup(
                            "Interpreter interruption and retirement failed.", (interruption, cleanup),
                        )
                        raise InterpreterRetirementError(_chat_diagnostic(failure, secrets=self._secrets)) from failure
                    raise
                except BaseException as operation:
                    try:
                        await self.retire()
                    except asyncio.CancelledError as interruption:
                        failure = BaseExceptionGroup(
                            "Interpreter exchange failed and retirement was interrupted.", (operation, interruption),
                        )
                        if not self.endpoint.retirement_confirmed:
                            raise InterpreterRetirementError(_chat_diagnostic(failure, secrets=self._secrets)) from failure
                        raise interruption from operation
                    except BaseException as cleanup:
                        failure = BaseExceptionGroup("Interpreter exchange and retirement failed.", (operation, cleanup))
                        raise InterpreterRetirementError(_chat_diagnostic(failure, secrets=self._secrets)) from failure
                    raise
                else:
                    await self.retire()
        except ChatFailed as error:
            raise InterpreterTransportError(error.reason, diagnostic=_chat_diagnostic(error, secrets=self._secrets)) from error
        except TimeoutError as error:
            if not self.endpoint.retirement_confirmed:
                raise InterpreterRetirementError(_chat_diagnostic(error, secrets=self._secrets)) from error
            raise InterpreterTransportError("endpoint_unavailable", diagnostic=_chat_diagnostic(error, secrets=self._secrets)) from error
        if self._stopping:
            raise asyncio.CancelledError("Interpreter runtime closed before this turn could be accepted.")
        try:
            return _normalize_assistant(message)
        except (UnicodeError, ValueError, TypeError, RecursionError) as error:
            raise InterpreterTransportError(
                "invalid_response_envelope", diagnostic=_chat_diagnostic(error, secrets=self._secrets),
            ) from error


def load_openai_chat_endpoint_specs(
    directory: str | Path, policy: OpenAIChatCallPolicy, /,
) -> tuple[OpenAIChatEndpointSpec, ...]:
    raw_configs = _snapshot_endpoint_configs(Path(directory))
    if not raw_configs:
        raise ValueError("interpreter configuration directory has no TOML files")
    specs = tuple(_parse_config(raw, policy) for raw in raw_configs)
    ids = [spec.endpoint.configuration_id for spec in specs]
    if len(set(ids)) != len(ids):
        raise ValueError("interpreter configuration IDs must be unique")
    return specs


def bind_openai_chat_endpoints(
    specs, policy, /, *, submit_interpretation_description,
    submit_interpretation_value_schema, report_input_problem_description,
) -> OpenAIChatEndpoints:
    tools = _interpreter_tools(
        submit_interpretation_description=submit_interpretation_description,
        submit_interpretation_value_schema=submit_interpretation_value_schema,
        report_input_problem_description=report_input_problem_description,
    )
    secrets = tuple(spec.endpoint.api_key for spec in specs)
    calls = []
    for spec in specs:
        endpoint = ChatEndpoint(spec.endpoint, transport=spec.http.new_transport(),
                                request_bytes=_MAX_REQUEST_BYTES, response_bytes=_MAX_RESPONSE_BYTES)
        calls.append(_OpenAIChatCall(endpoint, policy, tools, secrets))
    return OpenAIChatEndpoints(calls)


def _snapshot_endpoint_configs(directory: Path) -> tuple[bytes, ...]:
    try:
        return read_ordered_bounded_regular_files(
            directory,
            filename_suffix=".toml",
            maximum_directory_entries=_MAX_CONFIG_DIRECTORY_ENTRIES,
            maximum_files=MAX_INTERPRETER_ENDPOINTS,
            maximum_file_bytes=_MAX_CONFIG_BYTES,
        )
    except LocalInputSnapshotError as error:
        _raise_config_snapshot_error(error.reason)


def _interpreter_tools(
    *,
    submit_interpretation_description: str,
    submit_interpretation_value_schema: dict[str, object],
    report_input_problem_description: str,
) -> tuple[dict[str, object], dict[str, object]]:
    for name, description in (
        ("submit_interpretation_description", submit_interpretation_description),
        ("report_input_problem_description", report_input_problem_description),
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
                "name": InterpreterTool.REPORT_INPUT_PROBLEM,
                "description": report_input_problem_description,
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


def _parse_config(raw: bytes, policy: OpenAIChatCallPolicy) -> OpenAIChatEndpointSpec:
    document = _parse_config_document(raw)
    require_interpreter_endpoint_identity(configuration_id=document["id"], model=document["model"])
    reasoning = document.get("reasoning_effort")
    _require_reasoning_effort(reasoning)
    endpoint = ChatEndpointSpec(
        configuration_id=document["id"], model=document["model"],
        url=_chat_completions_url(document["base_url"]), api_key=document["api_key"],
        reasoning_effort=reasoning,
    )
    table = {"exchange_seconds": policy.request_timeout_seconds, "retirement_seconds": _RETIREMENT_SECONDS}
    if "ca_file" in document:
        selected = document["ca_file"]
        if type(selected) is not str or not Path(selected).is_absolute():
            raise ValueError("interpreter ca_file must be an explicit absolute path")
        table["ca_file"] = selected

    def read_ca(path, *, maximum_bytes, label):
        return read_bounded_regular_file(Path(path), maximum_bytes=maximum_bytes)

    settings = https_settings(table, "Interpreter endpoint", read_ca)
    return OpenAIChatEndpointSpec(endpoint=endpoint, http=settings)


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


def _chat_completions_url(value: object) -> str:
    """Return the transport-validated URL for the fixed interpreter route."""

    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or any(
            ord(character) <= 0x20 or ord(character) == 0x7F
            for character in value
        )
    ):
        raise ValueError("invalid interpreter base URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("invalid interpreter base URL") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid interpreter base URL")
    path = parsed.path.rstrip("/")
    canonical = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    try:
        # Validate with the transport that will send the request so URL syntax
        # accepted here cannot fail as an uncategorized error after admission.
        return str(httpx.URL(canonical + "/chat/completions"))
    except httpx.InvalidURL:
        raise ValueError("invalid interpreter base URL") from None


def _require_timeout(value: object, field_name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{field_name} must be positive and finite")
    try:
        valid = math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{field_name} must be positive and finite")
    return float(value)


def _normalize_assistant(raw_message: dict[str, object]) -> InterpreterTurn:
    content = raw_message.get("content")
    if content is not None and type(content) is not str:
        raise ValueError

    assistant_message: dict[str, object] = {
        "role": "assistant",
        "content": content,
    }
    # Some reasoning-capable providers require prior thinking on tool-result
    # turns. The generic repair loop replays this message, so keep the optional
    # provider field rather than silently discarding it. The response-size cap
    # already bounds it; do not reinterpret it as ordinary assistant content.
    reasoning = raw_message.get("reasoning_content")
    if reasoning is not None:
        if type(reasoning) is not str:
            raise ValueError("reasoning_content must be text or null")
        assistant_message["reasoning_content"] = reasoning
    raw_tool_calls = raw_message.get("tool_calls")
    if raw_tool_calls is None:
        return InterpreterTurn(assistant_message, None, ())
    normalized = _normalize_tool_calls(raw_tool_calls)
    if normalized is None:
        return InterpreterTurn(assistant_message, None, None)
    assistant_message["tool_calls"] = normalized
    invocation = _parse_invocation(normalized)
    return InterpreterTurn(
        assistant_message,
        invocation,
        tuple(tool_call["id"] for tool_call in normalized),
    )


def _normalize_tool_calls(value: object) -> list[dict[str, object]] | None:
    if type(value) is not list or not value:
        return None
    normalized: list[dict[str, object]] = []
    for item in value:
        if type(item) is not dict:
            return None
        call_id = item.get("id")
        function = item.get("function")
        if (
            type(call_id) is not str
            or not call_id
            or item.get("type") != "function"
            or type(function) is not dict
            or type(function.get("name")) is not str
            or type(function.get("arguments")) is not str
        ):
            return None
        normalized.append(
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": function["name"],
                    "arguments": function["arguments"],
                },
            }
        )
    return normalized


def _parse_invocation(
    tool_calls: list[dict[str, object]],
) -> InterpreterToolInvocation | None:
    if len(tool_calls) != 1:
        return None
    function = tool_calls[0]["function"]
    if type(function) is not dict:
        return None
    try:
        arguments = json.loads(
            function["arguments"],
            object_pairs_hook=_object_without_duplicates,
        )
    except (json.JSONDecodeError, TypeError, RecursionError, ValueError):
        return None
    return InterpreterToolInvocation(function["name"], arguments)


def _object_without_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON member")
        value[key] = item
    return value
