"""Private E01 runner wire contract and bounded canonical-JSON framing."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import socket
import struct
from typing import Literal, cast

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    CanonicalJsonTypeError,
    CanonicalJsonValueError,
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


READY_SCHEMA_ID = "magnet.e01.runner.ready.v1"
GENERATE_REQUEST_SCHEMA_ID = "magnet.e01.runner.generate.request.v1"
GENERATE_RESPONSE_SCHEMA_ID = "magnet.e01.runner.generate.response.v1"
GENERATE_REJECTED_SCHEMA_ID = "magnet.e01.runner.generate.rejected.v1"
GENERATE_FAILED_SCHEMA_ID = "magnet.e01.runner.generate.failed.v1"

# These are E01 wire limits shared by its dependency-light owner and heavy
# runner. They are not generic runner defaults or scientific acceptance policy.
MAX_REQUEST_ID = 2**63 - 1
MAX_SEED = 2**63 - 1
MAX_CANDIDATES = 16
MAX_GENERATED_TOKENS = 256

GenerateOutcome = Literal[
    "succeeded",
    "rejected",
    "execution_failed",
]

# This is an allocation-safety capability, not semantic acceptance policy.
# A release may select a smaller exact limit, never a larger one.
MAX_FRAME_BYTES = 262_144
_HEADER = struct.Struct(">I")
_BOOT_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")


class RunnerSessionError(ValueError):
    """The peer violated the private E01 stream contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"E01 runner session failed: {reason}")


class RunnerSessionClosed(EOFError):
    """The owning peer closed the stream between complete frames."""


class RunnerRequestIndeterminate(RuntimeError):
    """A write was attempted but no exact final runner response was obtained."""

    def __init__(self) -> None:
        super().__init__("E01 runner request has no exact final response")


def validate_ready_document(document: JsonValue) -> str:
    """Validate one loaded-worker readiness frame and return its boot id."""

    if type(document) is not dict or set(document) != {"boot_id", "schema_id"}:
        raise RunnerSessionError("invalid_ready_shape")
    if document["schema_id"] != READY_SCHEMA_ID:
        raise RunnerSessionError("unsupported_ready_schema")
    boot_id = document["boot_id"]
    if type(boot_id) is not str or _BOOT_ID.fullmatch(boot_id) is None:
        raise RunnerSessionError("invalid_boot_id")
    return boot_id


def validate_generate_response(
    response: JsonValue,
    *,
    request: JsonValue,
) -> GenerateOutcome:
    """Validate one terminal response against the exact request it resolves."""

    request_json = validate_generate_request(request)
    if type(response) is not dict:
        raise RunnerSessionError("invalid_generate_response_shape")
    schema_id = response.get("schema_id")
    if schema_id == GENERATE_RESPONSE_SCHEMA_ID:
        _validate_generation_success(response, request=request_json)
        return "succeeded"
    if schema_id == GENERATE_REJECTED_SCHEMA_ID:
        _validate_failure_response(response, request=request_json)
        return "rejected"
    if schema_id == GENERATE_FAILED_SCHEMA_ID:
        _validate_failure_response(response, request=request_json)
        return "execution_failed"
    raise RunnerSessionError("unsupported_generate_response_schema")


def validate_generate_request(value: JsonValue) -> dict[str, JsonValue]:
    """Validate the dependency-light E01 command envelope and decode policy.

    Model-input conversion and loaded-vocabulary checks remain in the heavy
    runner; this function owns only facts both E01 peers must agree on.
    """

    if type(value) is not dict or set(value) != {
        "decode",
        "model_input",
        "request_id",
        "schema_id",
        "seed",
    }:
        raise RunnerSessionError("invalid_generate_request_shape")
    if value["schema_id"] != GENERATE_REQUEST_SCHEMA_ID:
        raise RunnerSessionError("unsupported_generate_request_schema")
    _require_bounded_int(
        value["request_id"],
        lower=0,
        upper=MAX_REQUEST_ID,
        reason="invalid_generate_request_id",
    )
    _require_bounded_int(
        value["seed"],
        lower=0,
        upper=MAX_SEED,
        reason="invalid_generate_seed",
    )
    decode = value["decode"]
    if type(decode) is not dict or set(decode) != {
        "do_sample",
        "max_new_tokens",
        "min_new_tokens",
        "num_beams",
        "num_return_sequences",
        "temperature",
        "top_k",
        "top_p",
        "use_cache",
    }:
        raise RunnerSessionError("invalid_generate_decode")
    maximum_tokens = _require_bounded_int(
        decode["max_new_tokens"],
        lower=1,
        upper=MAX_GENERATED_TOKENS,
        reason="invalid_generate_decode",
    )
    _require_bounded_int(
        decode["min_new_tokens"],
        lower=1,
        upper=maximum_tokens,
        reason="invalid_generate_decode",
    )
    candidate_count = _require_bounded_int(
        decode["num_return_sequences"],
        lower=1,
        upper=MAX_CANDIDATES,
        reason="invalid_generate_decode",
    )
    beam_count = _require_bounded_int(
        decode["num_beams"],
        lower=1,
        upper=MAX_CANDIDATES,
        reason="invalid_generate_decode",
    )
    do_sample = decode["do_sample"]
    if type(do_sample) is not bool or type(decode["use_cache"]) is not bool:
        raise RunnerSessionError("invalid_generate_decode")
    if not do_sample and candidate_count > beam_count:
        raise RunnerSessionError("invalid_generate_decode")
    top_k = decode["top_k"]
    if top_k is not None and (
        type(top_k) is not int or not 0 <= top_k <= 2**31 - 1
    ):
        raise RunnerSessionError("invalid_generate_decode")
    top_p = _require_decimal_float(decode["top_p"])
    temperature = _require_decimal_float(decode["temperature"])
    if not 0.0 < top_p <= 1.0 or temperature <= 0.0:
        raise RunnerSessionError("invalid_generate_decode")
    return value


def _require_bounded_int(
    value: JsonValue,
    *,
    lower: int,
    upper: int,
    reason: str,
) -> int:
    if type(value) is not int or not lower <= value <= upper:
        raise RunnerSessionError(reason)
    return value


def _require_decimal_float(value: JsonValue) -> float:
    if type(value) is not str or _DECIMAL.fullmatch(value) is None or value == "-0":
        raise RunnerSessionError("invalid_generate_decode")
    try:
        parsed = Decimal(value)
        converted = float(parsed)
    except (InvalidOperation, OverflowError):
        raise RunnerSessionError("invalid_generate_decode") from None
    if converted == float("inf") or converted == float("-inf"):
        raise RunnerSessionError("invalid_generate_decode")
    return converted


def _validate_generation_success(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
) -> None:
    if set(response) != {
        "branch",
        "candidates",
        "decode",
        "model_input",
        "request_id",
        "schema_id",
        "seed",
    }:
        raise RunnerSessionError("invalid_generate_response_shape")
    if response["branch"] != "nmr":
        raise RunnerSessionError("invalid_generate_branch")
    _require_execution_facts(response, request=request)

    decode = cast(dict[str, JsonValue], request["decode"])
    candidate_count = cast(int, decode["num_return_sequences"])
    maximum_tokens = cast(int, decode["max_new_tokens"])
    candidates = response["candidates"]
    if type(candidates) is not list or len(candidates) != candidate_count:
        raise RunnerSessionError("invalid_generate_candidates")
    for candidate in candidates:
        if type(candidate) is not dict or set(candidate) != {
            "text",
            "token_ids",
            "tokens",
        }:
            raise RunnerSessionError("invalid_generate_candidate_shape")
        token_ids = candidate["token_ids"]
        tokens = candidate["tokens"]
        text = candidate["text"]
        if (
            type(token_ids) is not list
            or not 1 <= len(token_ids) <= maximum_tokens
            or any(type(token_id) is not int or token_id < 0 for token_id in token_ids)
        ):
            raise RunnerSessionError("invalid_generate_token_ids")
        if (
            type(tokens) is not list
            or len(tokens) > len(token_ids)
            or any(type(token) is not str for token in tokens)
            or type(text) is not str
            or text != "".join(tokens)
        ):
            raise RunnerSessionError("invalid_generate_tokens")


def _validate_failure_response(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
) -> None:
    if set(response) != {"request_id", "schema_id"}:
        raise RunnerSessionError("invalid_generate_failure_shape")
    _require_matching_field(response, request=request, field_name="request_id")


def _require_execution_facts(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
) -> None:
    for field_name in ("request_id", "decode", "model_input", "seed"):
        _require_matching_field(response, request=request, field_name=field_name)


def _require_matching_field(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
    field_name: str,
) -> None:
    reason = f"generate_{field_name}_mismatch"
    try:
        matches = canonical_json_bytes(response[field_name]) == canonical_json_bytes(
            request[field_name]
        )
    except (CanonicalJsonTypeError, CanonicalJsonValueError):
        raise RunnerSessionError(reason) from None
    if not matches:
        raise RunnerSessionError(reason)


def receive_document(connection: socket.socket) -> JsonValue:
    """Receive one complete bounded canonical-JSON document."""

    header = _receive_exact(connection, _HEADER.size, between_frames=True)
    (body_size,) = _HEADER.unpack(header)
    if body_size == 0:
        raise RunnerSessionError("empty_frame")
    if body_size > MAX_FRAME_BYTES:
        raise RunnerSessionError("frame_too_large")
    body = _receive_exact(connection, body_size, between_frames=False)
    try:
        return parse_canonical_json_bytes(body)
    except CanonicalJsonDecodeError:
        raise RunnerSessionError("invalid_canonical_json") from None


def send_document(connection: socket.socket, document: JsonValue) -> None:
    """Send one complete bounded canonical-JSON document."""

    connection.sendall(_document_frame(document))


def exchange_generate_request(
    connection: socket.socket,
    request: JsonValue,
) -> tuple[GenerateOutcome, dict[str, JsonValue]]:
    """Send one valid command and require its exact correlated final response.

    Request validation and framing complete before the first write. Once a
    write is attempted, transport loss or a truncated response cannot prove
    whether the runner acquired the command, so this function closes the owner
    session before reporting an indeterminate request. A complete malformed or
    drifting response is instead fatal protocol drift.
    """

    request_json = validate_generate_request(request)
    try:
        frame = _document_frame(request_json)
    except (CanonicalJsonTypeError, CanonicalJsonValueError):
        raise RunnerSessionError("invalid_generate_request_json") from None

    try:
        connection.sendall(frame)
        response = receive_document(connection)
        outcome = validate_generate_response(response, request=request_json)
    except RunnerSessionClosed:
        connection.close()
        raise RunnerRequestIndeterminate() from None
    except RunnerSessionError as error:
        connection.close()
        if error.reason == "truncated_frame":
            raise RunnerRequestIndeterminate() from None
        raise
    except OSError:
        connection.close()
        raise RunnerRequestIndeterminate() from None

    return outcome, cast(dict[str, JsonValue], response)


def _document_frame(document: JsonValue) -> bytes:
    body = canonical_json_bytes(document)
    if not body or len(body) > MAX_FRAME_BYTES:
        raise RunnerSessionError("frame_too_large")
    return _HEADER.pack(len(body)) + body


def _receive_exact(
    connection: socket.socket,
    size: int,
    *,
    between_frames: bool,
) -> bytes:
    chunks: list[bytes] = []
    received = 0
    while received < size:
        chunk = connection.recv(size - received)
        if not chunk:
            if between_frames and received == 0:
                raise RunnerSessionClosed("owner session closed")
            raise RunnerSessionError("truncated_frame")
        chunks.append(chunk)
        received += len(chunk)
    return b"".join(chunks)
