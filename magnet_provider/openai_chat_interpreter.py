"""Adapt generic interpreter turns to bounded OpenAI Chat Completions calls.

This module owns endpoint-file parsing, authenticated HTTP attempts, response
release, and normalization into transport-neutral turns. Endpoint fallback,
protocol repair, and model-specific value construction remain with the generic
interpreter and its injected capability.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import stat
import tomllib
from urllib.parse import urlsplit, urlunsplit

import httpx

from magnet_provider.http_response import best_effort_release_response
from magnet_provider.interpreter import (
    MAX_INTERPRETER_ENDPOINTS,
    InterpreterEndpoint,
    InterpreterPrompt,
    InterpreterTool,
    InterpreterToolInvocation,
    InterpreterTransportError,
    InterpreterTurn,
)


_MAX_HTTP_ATTEMPTS = 2
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
_RETRY_DELAY_SECONDS = 1.0
# OpenAI documents 401 as permanent. This deployment has also observed it
# intermittently among successful calls, so one retry is cheaper and more
# robust than depending on undocumented error-body distinctions.
_RETRYABLE_HTTP_STATUSES = frozenset({401, 408, 409, 429, 500, 502, 503, 504})
_REQUIRED_CONFIG_FIELDS = {"id", "base_url", "api_key", "model"}
_OPTIONAL_CONFIG_FIELDS = {"reasoning_effort"}
_REASONING_EFFORTS = {
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
}
_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": InterpreterTool.SUBMIT_INTERPRETATION,
            "description": "Submit the complete interpreted value.",
            "parameters": {
                "type": "object",
                "properties": {"value": {}},
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": InterpreterTool.REPORT_INPUT_PROBLEM,
            "description": "Explain why the source cannot be interpreted reliably.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
                "additionalProperties": False,
            },
        },
    },
]


@dataclass(frozen=True, slots=True)
class _EndpointConfig:
    configuration_id: str
    url: str
    api_key: str = field(repr=False)
    model: str
    reasoning_effort: str | None


class OpenAIChatEndpoints:
    """Ordered generic endpoints plus the response releases they initiate."""

    __slots__ = ("_pending_response_releases", "endpoints")

    def __init__(
        self,
        endpoints: tuple[InterpreterEndpoint, ...],
        pending_response_releases: set[asyncio.Task[None]],
    ) -> None:
        self.endpoints = endpoints
        self._pending_response_releases = pending_response_releases

    async def join_response_releases(self) -> None:
        """Prove every scheduled response release has reached a terminal state."""

        while self._pending_response_releases:
            await asyncio.gather(*tuple(self._pending_response_releases))


class _OpenAIChatCall:
    __slots__ = (
        "_api_key",
        "_http_client",
        "_model",
        "_reasoning_effort",
        "_pending_response_releases",
        "_request_timeout_seconds",
        "_turn_timeout_seconds",
        "_url",
    )

    def __init__(
        self,
        config: _EndpointConfig,
        *,
        http_client: httpx.AsyncClient,
        pending_response_releases: set[asyncio.Task[None]],
        request_timeout_seconds: float,
        turn_timeout_seconds: float,
    ) -> None:
        self._api_key = config.api_key
        self._http_client = http_client
        self._model = config.model
        self._reasoning_effort = config.reasoning_effort
        self._pending_response_releases = pending_response_releases
        self._request_timeout_seconds = request_timeout_seconds
        self._turn_timeout_seconds = turn_timeout_seconds
        self._url = config.url

    async def __call__(self, prompt: InterpreterPrompt) -> InterpreterTurn:
        """Return a normalized turn; classify expected failures without content.

        Both HTTP attempts and their delay share the turn deadline. Any acquired
        response that cannot be released synchronously remains process-owned
        for bounded shutdown cleanup.
        """

        request_body: dict[str, object] = {
            "model": self._model,
            "messages": prompt,
            "tools": _TOOLS,
            "tool_choice": "required",
            "stream": False,
        }
        if self._reasoning_effort is not None:
            request_body["reasoning_effort"] = self._reasoning_effort
        deadline = (
            asyncio.get_running_loop().time() + self._turn_timeout_seconds
        )
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in range(_MAX_HTTP_ATTEMPTS):
                    final_attempt = attempt + 1 == _MAX_HTTP_ATTEMPTS
                    try:
                        # A stalled request must leave time for the promised
                        # retry. The enclosing turn deadline remains the owner
                        # of both attempts, their backoff, and cleanup.
                        async with asyncio.timeout(
                            self._request_timeout_seconds
                        ):
                            status, response_body = await self._post_once(
                                request_body,
                                deadline=deadline,
                            )
                    except (httpx.TransportError, TimeoutError):
                        if final_attempt:
                            raise
                    else:
                        if status == 200:
                            if response_body is None:
                                raise InterpreterTransportError(
                                    "response_too_large"
                                )
                            break
                        if final_attempt or status not in _RETRYABLE_HTTP_STATUSES:
                            raise InterpreterTransportError(f"http_{status}")

                    # Retrying here, rather than in generic interpretation,
                    # keeps endpoint fallback and protocol repair independent
                    # of OpenAI-specific operational failures. The sleep and
                    # both attempts remain inside the one advertised deadline.
                    await asyncio.sleep(_RETRY_DELAY_SECONDS)
        except (httpx.TransportError, TimeoutError):
            raise InterpreterTransportError("endpoint_unavailable") from None

        try:
            return _parse_completion(response_body)
        except (UnicodeError, ValueError, TypeError, RecursionError):
            raise InterpreterTransportError("invalid_response_envelope") from None

    async def _post_once(
        self,
        body: dict[str, object],
        *,
        deadline: float,
    ) -> tuple[int, bytes | None]:
        request = self._http_client.build_request(
            "POST",
            self._url,
            headers={"Authorization": f"Bearer {self._api_key}"},
            json=body,
            # __call__ owns one aggregate deadline across retry and backoff.
            # Client per-phase defaults would add a hidden, shorter timeout.
            timeout=None,
        )
        response: httpx.Response | None = None
        try:
            response = await self._http_client.send(request, stream=True)
            status = response.status_code
            if status != 200:
                response_body: bytes | None = b""
            else:
                response_body = await _read_bounded_response(response)
        except asyncio.CancelledError:
            if response is not None:
                self._schedule_response_release(response, deadline=deadline)
            raise
        except (httpx.TransportError, httpx.DecodingError):
            if response is not None:
                release = self._schedule_response_release(
                    response,
                    deadline=deadline,
                )
                await asyncio.shield(release)
            raise httpx.TransportError("response delivery failed") from None
        except Exception:
            if response is not None:
                release = self._schedule_response_release(
                    response,
                    deadline=deadline,
                )
                await asyncio.shield(release)
                if response.is_closed:
                    # httpx closes after stream exhaustion, before its byte
                    # iterator declares the body complete. A close exception
                    # is therefore an incomplete delivery at this boundary,
                    # not a trustworthy model result followed by housekeeping.
                    raise httpx.TransportError("response close failed") from None
            # Do not disguise an adapter or invariant defect as endpoint
            # unavailability; generic fallback is only for operational errors.
            raise
        except BaseException:
            if response is not None:
                release = self._schedule_response_release(
                    response,
                    deadline=deadline,
                )
                await asyncio.shield(release)
            raise

        try:
            # The enclosing turn timeout already owns this deadline. A nested
            # timeout at the same instant would make cancellation ownership
            # depend on asyncio's internal cancellation-count ordering.
            await response.aclose()
        except asyncio.CancelledError:
            self._schedule_response_release(response, deadline=deadline)
            raise
        except Exception:
            # This path is reachable for statuses whose body we deliberately
            # ignore. Preserve that authoritative status while retrying the
            # raw stream release in the background.
            self._schedule_response_release(response, deadline=deadline)
        return status, response_body

    def _schedule_response_release(
        self,
        response: httpx.Response,
        *,
        deadline: float,
    ) -> asyncio.Task[None]:
        """Release an acquired response without delaying caller cancellation."""

        release = asyncio.create_task(
            best_effort_release_response(response, deadline=deadline),
            name="interpreter-response-release",
        )
        self._pending_response_releases.add(release)
        release.add_done_callback(self._pending_response_releases.discard)
        return release


async def _read_bounded_response(response: httpx.Response) -> bytes | None:
    body = bytearray()
    remaining = _MAX_RESPONSE_BYTES + 1
    async for chunk in response.aiter_bytes():
        if not chunk:
            continue
        # Bound our buffer even when content decoding yields one oversized
        # chunk; the sentinel byte is enough to classify the response.
        if len(chunk) >= remaining:
            body.extend(chunk[:remaining])
            return None
        body.extend(chunk)
        remaining -= len(chunk)
    return bytes(body)


def load_openai_chat_endpoints(
    directory: str | Path,
    *,
    http_client: httpx.AsyncClient,
    request_timeout_seconds: float,
    turn_timeout_seconds: float,
) -> OpenAIChatEndpoints:
    """Load one ordered endpoint per TOML file from a runtime directory.

    Filenames determine fallback order. Their contents are read once at
    composition; unlike prompts, endpoint identity and credentials cannot
    change underneath an in-flight provider process.
    """

    if not isinstance(http_client, httpx.AsyncClient):
        raise TypeError("http_client must be an httpx.AsyncClient")
    request_timeout = _require_timeout(
        request_timeout_seconds,
        "request_timeout_seconds",
    )
    turn_timeout = _require_timeout(turn_timeout_seconds, "turn_timeout_seconds")
    minimum_retry_envelope = (
        _MAX_HTTP_ATTEMPTS * request_timeout + _RETRY_DELAY_SECONDS
    )
    if turn_timeout < minimum_retry_envelope:
        raise ValueError(
            "turn_timeout_seconds must cover both request attempts and their "
            "retry delay"
        )
    config_directory = Path(directory)
    try:
        directory_status = config_directory.stat(follow_symlinks=False)
        if not stat.S_ISDIR(directory_status.st_mode):
            raise ValueError
        paths = sorted(config_directory.glob("*.toml"))
    except (OSError, ValueError):
        raise ValueError("interpreter configuration directory is unreadable") from None
    if not paths:
        raise ValueError("interpreter configuration directory has no TOML files")
    if len(paths) > MAX_INTERPRETER_ENDPOINTS:
        raise ValueError(
            f"at most {MAX_INTERPRETER_ENDPOINTS} interpreter endpoints are supported"
        )

    configs = tuple(_read_config(path) for path in paths)
    endpoints: list[InterpreterEndpoint] = []
    pending_response_releases: set[asyncio.Task[None]] = set()
    for config in configs:
        call = _OpenAIChatCall(
            config,
            http_client=http_client,
            pending_response_releases=pending_response_releases,
            request_timeout_seconds=request_timeout,
            turn_timeout_seconds=turn_timeout,
        )
        try:
            endpoint = InterpreterEndpoint(
                config.configuration_id,
                config.model,
                call,
            )
        except TypeError:
            # Endpoint provenance is generic result evidence. Keep its one
            # contract in InterpreterEndpoint while projecting config rejection
            # locally. The narrow handler must not relabel call construction.
            raise ValueError("invalid interpreter endpoint identity") from None
        endpoints.append(endpoint)
    configuration_ids = [endpoint.configuration_id for endpoint in endpoints]
    if len(set(configuration_ids)) != len(configuration_ids):
        raise ValueError("interpreter configuration IDs must be unique")
    return OpenAIChatEndpoints(tuple(endpoints), pending_response_releases)


def _read_config(path: Path) -> _EndpointConfig:
    """Read bounded regular-file TOML without following or blocking on devices."""

    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError
        with os.fdopen(descriptor, "rb") as config_file:
            descriptor = -1
            raw = config_file.read(_MAX_CONFIG_BYTES + 1)
    except (OSError, ValueError):
        raise ValueError("invalid interpreter endpoint configuration") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if len(raw) > _MAX_CONFIG_BYTES:
        raise ValueError("invalid interpreter endpoint configuration")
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

    configuration_id = document["id"]
    model = document["model"]
    api_key = document["api_key"]
    reasoning_effort = document.get("reasoning_effort")
    if type(api_key) is not str or not api_key:
        raise ValueError("invalid interpreter API key")
    if (
        reasoning_effort is not None
        and (
            type(reasoning_effort) is not str
            or reasoning_effort not in _REASONING_EFFORTS
        )
    ):
        raise ValueError("invalid interpreter reasoning effort")
    return _EndpointConfig(
        configuration_id=configuration_id,
        url=_chat_completions_url(document["base_url"]),
        api_key=api_key,
        model=model,
        reasoning_effort=reasoning_effort,
    )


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
        parsed.scheme not in {"http", "https"}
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
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ValueError(f"{field_name} must be positive and finite")
    return float(value)


def _parse_completion(body: bytes) -> InterpreterTurn:
    document = json.loads(
        body.decode("utf-8", errors="strict"),
        object_pairs_hook=_object_without_duplicates,
    )
    if type(document) is not dict:
        raise ValueError
    choices = document.get("choices")
    if type(choices) is not list or len(choices) != 1 or type(choices[0]) is not dict:
        raise ValueError
    raw_message = choices[0].get("message")
    if type(raw_message) is not dict or raw_message.get("role") != "assistant":
        raise ValueError
    content = raw_message.get("content")
    if content is not None and type(content) is not str:
        raise ValueError

    assistant_message: dict[str, object] = {
        "role": "assistant",
        "content": content,
    }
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
