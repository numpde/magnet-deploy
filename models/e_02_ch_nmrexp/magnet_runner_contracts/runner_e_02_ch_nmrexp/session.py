"""E02 request/response contract bound to generic runner-session mechanics."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
import socket
from typing import cast

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientNmrInput,
    ClientInputError,
)

from provider_core.result_verbosity import ResultVerbosity
from magnet_provider.canonical_json import (
    CanonicalJsonTypeError,
    CanonicalJsonValueError,
    JsonValue,
    canonical_json_bytes,
)
from magnet_provider.failure_message import is_failure_message
from magnet_provider.runner_session import (
    RunnerSessionError,
    ScientificRetryRequiresCpu,
    RunnerTerminalOutcome,
    receive_runner_document,
    send_runner_document,
)


READY_SCHEMA_ID = "magnet.e02.runner.ready.v1"
GENERATE_REQUEST_SCHEMA_ID = "magnet.e02.runner.generate.request.v3"
GENERATE_RESPONSE_SCHEMA_ID = "magnet.e02.runner.generate.response.v2"
GENERATE_REJECTED_SCHEMA_ID = "magnet.e02.runner.generate.rejected.v2"
GENERATE_FAILED_SCHEMA_ID = "magnet.e02.runner.generate.failed.v2"
GENERATE_RESULT_TOO_LARGE_SCHEMA_ID = "magnet.e02.runner.generate.result-too-large.v1"
VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID = (
    "magnet.e02.runner.validate-model-input.request.v1"
)
VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID = (
    "magnet.e02.runner.validate-model-input.response.v1"
)
MODEL_INPUT_REJECTED_SCHEMA_ID = "magnet.e02.runner.model-input.rejected.v1"

# These are E02 wire limits shared by its dependency-light owner and heavy
# runner. They are not generic runner defaults or scientific acceptance policy.
MAX_REQUEST_ID = 2**63 - 1
MAX_SEED = 2**63 - 1
MAX_CANDIDATES = 100
MAX_GENERATED_TOKENS = 256

# This is an allocation-safety capability, not semantic acceptance policy.
# A release may select a smaller exact limit, never a larger one.
MAX_FRAME_BYTES = 262_144
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")


def encode_model_input(value: ClientNmrInput) -> dict[str, JsonValue]:
    """Encode the authoritative typed input for the float-free E02 wire."""

    payload = value.as_json_dict()
    for spectrum in cast(dict[str, dict[str, object]], payload["nmr"]).values():
        spectrum["mhz"] = _encode_measurement(spectrum["mhz"])
        for peak in cast(list[dict[str, object]], spectrum["peaks"]):
            for field in ("integral", "shift_hi", "shift_lo"):
                peak[field] = _encode_measurement(peak[field])
            peak["j_vals"] = [
                _encode_measurement(item)
                for item in cast(list[float | int | None], peak["j_vals"])
            ]
    return cast(dict[str, JsonValue], payload)


def decode_model_input(value: JsonValue) -> ClientNmrInput:
    """Decode one E02 wire value through the authoritative typed constructor."""

    try:
        model_input = _require_exact_object(value, {"atom_inventory", "nmr"})
        atom_inventory = model_input["atom_inventory"]
        nmr = model_input["nmr"]
        if type(nmr) is not dict:
            raise ValueError
        decoded_nmr: dict[str, object] = {}
        for nucleus, spectrum_value in nmr.items():
            spectrum = _require_exact_object(
                spectrum_value, {"mhz", "peaks", "solvent"}
            )
            peaks = spectrum["peaks"]
            if type(peaks) is not list:
                raise ValueError
            decoded_peaks: list[dict[str, object]] = []
            for peak_value in peaks:
                peak = _require_exact_object(
                    peak_value,
                    {"integral", "j_vals", "multiplicity", "shift_hi", "shift_lo"},
                )
                j_values = peak["j_vals"]
                if type(j_values) is not list:
                    raise ValueError
                decoded_peaks.append(
                    {
                        "integral": _require_optional_decimal_float(peak["integral"]),
                        "j_vals": [
                            _require_optional_decimal_float(item) for item in j_values
                        ],
                        "multiplicity": peak["multiplicity"],
                        "shift_hi": _require_optional_decimal_float(peak["shift_hi"]),
                        "shift_lo": _require_optional_decimal_float(peak["shift_lo"]),
                    }
                )
            decoded_nmr[nucleus] = {
                "mhz": _require_optional_decimal_float(spectrum["mhz"]),
                "peaks": decoded_peaks,
                "solvent": spectrum["solvent"],
            }
        decoded = {
            "atom_inventory": atom_inventory,
            "nmr": decoded_nmr,
        }
    except (TypeError, ValueError) as error:
        raise ClientInputError(str(error)) from error

    return ClientNmrInput.from_json_dict(decoded)


def _encode_measurement(value: object) -> str | None:
    if value is None:
        return None
    if type(value) not in (float, int):
        raise RunnerSessionError("invalid_model_input_projection")
    # The wire deliberately forbids exponent notation. Decimal(str(...))
    # preserves caller precision while `f` expands any exponent.
    decimal = Decimal(str(value))
    if not decimal.is_finite():
        raise RunnerSessionError("invalid_model_input_projection")
    rendered = format(decimal, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered == "-0" else rendered


def validate_ready_document(document: JsonValue, *, require_cpu: bool = False) -> None:
    """Validate the loaded device before admitting a worker for use."""

    if type(document) is not dict or set(document) != {"schema_id", "device"}:
        raise RunnerSessionError("invalid_ready_shape")
    if document["schema_id"] != READY_SCHEMA_ID:
        raise RunnerSessionError("unsupported_ready_schema")
    if document["device"] not in ("cpu", "cuda"):
        raise RunnerSessionError("invalid_ready_device")
    if require_cpu and document["device"] != "cpu":
        raise ScientificRetryRequiresCpu()


def validate_generate_response(
    response: JsonValue,
    request: JsonValue,
    /,
) -> RunnerTerminalOutcome:
    """Validate an untrusted response against the locally sent request snapshot."""

    request_json = cast(dict[str, JsonValue], request)
    if type(response) is not dict:
        raise RunnerSessionError("invalid_generate_response_shape")
    schema_id = response.get("schema_id")
    if schema_id == GENERATE_RESPONSE_SCHEMA_ID:
        _validate_generation_success(response, request=request_json)
        return RunnerTerminalOutcome.SUCCEEDED
    if schema_id == GENERATE_RESULT_TOO_LARGE_SCHEMA_ID:
        _validate_empty_correlated_response(
            response, request=request_json, operation="generate",
            reason="invalid_result_too_large_response",
        )
        return RunnerTerminalOutcome.RESULT_TOO_LARGE
    if schema_id == GENERATE_REJECTED_SCHEMA_ID:
        _validate_generation_terminal_diagnostic(
            response,
            request=request_json,
        )
        return RunnerTerminalOutcome.REQUEST_REJECTED
    if schema_id == MODEL_INPUT_REJECTED_SCHEMA_ID:
        _validate_model_input_rejection(
            response,
            request=request_json,
            operation="generate",
        )
        return RunnerTerminalOutcome.REQUEST_REJECTED
    if schema_id == GENERATE_FAILED_SCHEMA_ID:
        _validate_generation_terminal_diagnostic(
            response,
            request=request_json,
        )
        return RunnerTerminalOutcome.EXECUTION_FAILED
    raise RunnerSessionError("unsupported_generate_response_schema")


def validate_runner_response(
    response: JsonValue,
    request: JsonValue,
    /,
) -> RunnerTerminalOutcome:
    """Validate a response through the operation selected by its request."""

    if type(request) is not dict:
        raise RunnerSessionError("invalid_runner_request_shape")
    schema_id = request.get("schema_id")
    if schema_id == VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID:
        return validate_model_input_response(response, request)
    if schema_id == GENERATE_REQUEST_SCHEMA_ID:
        return validate_generate_response(response, request)
    raise RunnerSessionError("unsupported_runner_request_schema")


def validate_model_input_request(value: JsonValue) -> dict[str, JsonValue]:
    """Validate one provider-owned request for loaded-model admission."""

    if type(value) is not dict or set(value) != {
        "model_input",
        "request_id",
        "schema_id",
    }:
        raise RunnerSessionError("invalid_validate_model_input_request_shape")
    if value["schema_id"] != VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID:
        raise RunnerSessionError("unsupported_validate_model_input_request_schema")
    _require_bounded_int(
        value["request_id"],
        lower=0,
        upper=MAX_REQUEST_ID,
        reason="invalid_validate_model_input_request_id",
    )
    return value


def validate_model_input_response(
    response: JsonValue,
    request: JsonValue,
    /,
) -> RunnerTerminalOutcome:
    """Validate one loaded-model admission decision and its safe diagnostic."""

    request_json = cast(dict[str, JsonValue], request)
    if type(response) is not dict:
        raise RunnerSessionError("invalid_validate_model_input_response_shape")
    schema_id = response.get("schema_id")
    if schema_id == VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID:
        _validate_empty_correlated_response(
            response,
            request=request_json,
            operation="validate_model_input",
            reason="invalid_validate_model_input_response_shape",
        )
        return RunnerTerminalOutcome.SUCCEEDED
    if schema_id == MODEL_INPUT_REJECTED_SCHEMA_ID:
        _validate_model_input_rejection(
            response,
            request=request_json,
            operation="validate_model_input",
        )
        return RunnerTerminalOutcome.REQUEST_REJECTED
    raise RunnerSessionError("unsupported_validate_model_input_response_schema")


def validate_generate_request(value: JsonValue) -> dict[str, JsonValue]:
    """Validate a received E02 command envelope and decode policy.

    Model-input decoding and loaded-vocabulary checks execute only in the heavy
    runner; this function owns only facts both E02 peers must agree on.
    """

    if type(value) is not dict or set(value) != {
        "decode",
        "model_input",
        "request_id",
        "result_context",
        "maximum_result_bytes",
        "verbosity",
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
    if type(value["result_context"]) is not dict:
        raise RunnerSessionError("invalid_result_context")
    _require_bounded_int(
        value["maximum_result_bytes"], lower=1, upper=2**32 - 1,
        reason="invalid_result_byte_limit",
    )
    if type(value["verbosity"]) is not str or value["verbosity"] not in (level.value for level in ResultVerbosity):
        raise RunnerSessionError("invalid_result_verbosity")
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
        decode["min_new_tokens"], lower=0, upper=maximum_tokens,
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
    top_p_value = decode["top_p"]
    top_p = (
        None
        if top_p_value is None
        else _require_decimal_float(top_p_value, reason="invalid_generate_decode")
    )
    temperature = _require_decimal_float(
        decode["temperature"], reason="invalid_generate_decode"
    )
    if (top_p is not None and not 0.0 < top_p <= 1.0) or temperature <= 0.0:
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


def _require_decimal_float(value: JsonValue, *, reason: str) -> float:
    if type(value) is not str or _DECIMAL.fullmatch(value) is None or value == "-0":
        raise RunnerSessionError(reason)
    try:
        parsed = Decimal(value)
        converted = float(parsed)
    except (InvalidOperation, OverflowError):
        raise RunnerSessionError(reason) from None
    if converted == float("inf") or converted == float("-inf"):
        raise RunnerSessionError(reason)
    return converted


def _require_optional_decimal_float(value: JsonValue) -> float | None:
    if value is None:
        return None
    return _require_decimal_float(value, reason="invalid_model_input")


def _require_exact_object(
    value: JsonValue,
    expected_fields: set[str],
) -> dict[str, JsonValue]:
    if type(value) is not dict or set(value) != expected_fields:
        raise ValueError
    return value


def _validate_generation_success(response, *, request):
    if set(response) != {"schema_id", "request_id", "result_json"}:
        raise RunnerSessionError("invalid_generate_response_shape")
    _require_matching_field(response, request=request, operation="generate", field_name="request_id")
    if type(response["result_json"]) is not str or not response["result_json"]:
        raise RunnerSessionError("invalid_generate_result")


def _validate_empty_correlated_response(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
    operation: str,
    reason: str,
) -> None:
    if set(response) != {"request_id", "schema_id"}:
        raise RunnerSessionError(reason)
    _require_matching_field(
        response,
        request=request,
        operation=operation,
        field_name="request_id",
    )


def _validate_model_input_rejection(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
    operation: str,
) -> None:
    if set(response) != {"diagnostic", "request_id", "schema_id"}:
        raise RunnerSessionError("invalid_model_input_rejection_shape")
    _require_matching_field(
        response,
        request=request,
        operation=operation,
        field_name="request_id",
    )
    if not is_failure_message(response["diagnostic"]):
        raise RunnerSessionError("invalid_model_input_rejection_diagnostic")


def _validate_generation_terminal_diagnostic(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
) -> None:
    fields = {"diagnostic", "request_id", "schema_id"}
    if response["schema_id"] == GENERATE_FAILED_SCHEMA_ID:
        fields.add("failure_kind")
    if set(response) != fields:
        raise RunnerSessionError("invalid_generate_failure_shape")
    if response["schema_id"] == GENERATE_FAILED_SCHEMA_ID and response["failure_kind"] not in ("model_operation", "other"):
        raise RunnerSessionError("invalid_generate_failure_kind")
    _require_matching_field(
        response, request=request, operation="generate", field_name="request_id"
    )
    if not is_failure_message(response["diagnostic"]):
        raise RunnerSessionError("invalid_generate_failure_diagnostic")


def _require_matching_field(
    response: dict[str, JsonValue],
    *,
    request: dict[str, JsonValue],
    operation: str,
    field_name: str,
) -> None:
    reason = f"{operation}_{field_name}_mismatch"
    try:
        matches = canonical_json_bytes(response[field_name]) == canonical_json_bytes(
            request[field_name]
        )
    except (CanonicalJsonTypeError, CanonicalJsonValueError):
        raise RunnerSessionError(reason) from None
    if not matches:
        raise RunnerSessionError(reason)


def receive_document(connection: socket.socket) -> JsonValue:
    """Receive one E02-cap-bounded canonical-JSON document."""

    return receive_runner_document(
        connection,
        maximum_frame_bytes=MAX_FRAME_BYTES,
    )


def send_document(connection: socket.socket, document: JsonValue) -> None:
    """Send one E02-cap-bounded canonical-JSON document."""

    send_runner_document(
        connection,
        document,
        maximum_frame_bytes=MAX_FRAME_BYTES,
    )
