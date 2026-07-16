"""E01 request/response contract bound to generic runner-session mechanics."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import socket
from typing import cast

from magnet_provider.canonical_json import (
    CanonicalJsonTypeError,
    CanonicalJsonValueError,
    JsonValue,
    canonical_json_bytes,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerSessionClient,
    RunnerSessionError,
    RunnerTerminalOutcome,
    exchange_runner_request,
    open_ready_runner_session as _open_ready_runner_session,
    receive_runner_document,
    send_runner_document,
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

# This is an allocation-safety capability, not semantic acceptance policy.
# A release may select a smaller exact limit, never a larger one.
MAX_FRAME_BYTES = 262_144
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")


def project_model_input(value: object) -> JsonValue:
    """Project facade JSON into the E01 wire's float-free JSON domain."""

    if type(value) is float:
        # The wire deliberately forbids exponent notation. The facade has
        # already rounded its finite floats; Decimal(str(...)) preserves that
        # spelling while `f` expands any exponent into a plain decimal.
        decimal = Decimal(str(value))
        if not decimal.is_finite():
            raise RunnerSessionError("invalid_model_input_projection")
        rendered = format(decimal, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered == "-0" else rendered
    if type(value) is list:
        return [project_model_input(item) for item in value]
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise RunnerSessionError("invalid_model_input_projection")
        return {key: project_model_input(item) for key, item in value.items()}
    if value is None or type(value) in (bool, int, str):
        return value
    raise RunnerSessionError("invalid_model_input_projection")


def validate_ready_document(document: JsonValue) -> None:
    """Validate one loaded-worker readiness frame."""

    if type(document) is not dict or set(document) != {"schema_id"}:
        raise RunnerSessionError("invalid_ready_shape")
    if document["schema_id"] != READY_SCHEMA_ID:
        raise RunnerSessionError("unsupported_ready_schema")


def validate_generate_response(
    response: JsonValue,
    request: JsonValue,
    /,
) -> RunnerTerminalOutcome:
    """Validate one terminal response against the exact request it resolves."""

    request_json = validate_generate_request(request)
    if type(response) is not dict:
        raise RunnerSessionError("invalid_generate_response_shape")
    schema_id = response.get("schema_id")
    if schema_id == GENERATE_RESPONSE_SCHEMA_ID:
        _validate_generation_success(response, request=request_json)
        return RunnerTerminalOutcome.SUCCEEDED
    if schema_id == GENERATE_REJECTED_SCHEMA_ID:
        _validate_failure_response(response, request=request_json)
        return RunnerTerminalOutcome.REQUEST_REJECTED
    if schema_id == GENERATE_FAILED_SCHEMA_ID:
        _validate_failure_response(response, request=request_json)
        return RunnerTerminalOutcome.EXECUTION_FAILED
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
    """Receive one E01-cap-bounded canonical-JSON document."""

    return receive_runner_document(
        connection,
        maximum_frame_bytes=MAX_FRAME_BYTES,
    )


def send_document(connection: socket.socket, document: JsonValue) -> None:
    """Send one E01-cap-bounded canonical-JSON document."""

    send_runner_document(
        connection,
        document,
        maximum_frame_bytes=MAX_FRAME_BYTES,
    )


def open_ready_runner_session(
    socket_path: str,
    *,
    startup_deadline: float,
) -> socket.socket:
    """Connect to one private E01 runner and require loaded-worker readiness.

    ``startup_deadline`` is an absolute ``time.monotonic()`` value covering
    endpoint discovery, connect, and the complete readiness frame. A successful
    return clears the startup timeout; the request owner chooses its operation
    deadline separately.
    """

    return _open_ready_runner_session(
        socket_path,
        startup_deadline=startup_deadline,
        maximum_frame_bytes=MAX_FRAME_BYTES,
        validate_ready=validate_ready_document,
    )


def exchange_generate_request(
    connection: socket.socket,
    request: JsonValue,
) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
    """Send one valid command and require its exact correlated final response.

    Request validation and framing complete before the first write. Once a
    write is attempted, transport loss or a truncated response cannot prove
    whether the runner acquired the command, so this function closes the owner
    session before reporting an indeterminate request. A complete malformed or
    drifting response is instead fatal protocol drift.
    """

    request_json = validate_generate_request(request)
    outcome, response = exchange_runner_request(
        connection,
        request_json,
        maximum_frame_bytes=MAX_FRAME_BYTES,
        validate_response=validate_generate_response,
    )
    return outcome, cast(dict[str, JsonValue], response)


class E01RunnerGenerator:
    """Project E01 generation calls onto one generic ready runner session."""

    def __init__(
        self,
        connection: socket.socket,
        *,
        request_timeout: float,
    ) -> None:
        self._session = RunnerSessionClient(
            connection,
            exchange=exchange_generate_request,
            request_timeout=request_timeout,
        )
        self._next_request_id = 1

    async def aclose(self) -> None:
        """Retire this runner boot and join its active blocking exchange."""

        await self._session.aclose()

    async def generate(
        self,
        *,
        model_input: dict[str, JsonValue],
        seed: int,
        decode: dict[str, JsonValue],
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        if self._next_request_id > MAX_REQUEST_ID:
            raise RuntimeError("E01 runner request ids are exhausted")
        request_id = self._next_request_id
        self._next_request_id += 1
        request = validate_generate_request(
            {
                "decode": decode,
                "model_input": model_input,
                "request_id": request_id,
                "schema_id": GENERATE_REQUEST_SCHEMA_ID,
                "seed": seed,
            }
        )

        try:
            outcome, response = await self._session.exchange(request)
        except (RunnerRequestIndeterminate, RunnerSessionError):
            # No later request may reuse a stream whose exact response is unknown
            # or whose complete response violated the E01 protocol.
            self._session.retire()
            raise

        match outcome:
            case RunnerTerminalOutcome.SUCCEEDED:
                pass
            case RunnerTerminalOutcome.REQUEST_REJECTED:
                # E01 rejects before model execution and explicitly keeps this
                # loaded boot reusable for the next serial request.
                pass
            case RunnerTerminalOutcome.EXECUTION_FAILED:
                # The worker sends this terminal response and exits; retiring the
                # owner side prevents a race with that process shutdown.
                self._session.retire()
        return outcome, cast(dict[str, JsonValue], response)
