"""Own G01 prediction frames over the shared private runner-session mechanics.

Provenance: E02's typed input codec, correlated frames and bounded transport.
G01 needs only unchanged SMILES and independent H/C solvent requests; the
pinned ForwardInput constructor owns value validity. Loaded chemistry and
output usability belong to the worker, not these structural wire checks.
These schemas are private runner contracts, not public API activation.
"""

from __future__ import annotations

import re
import socket
from typing import cast

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.canonical_json import JsonValue
from magnet_provider.failure_message import is_failure_message
from magnet_provider.runner_session import (
    RunnerSessionError,
    RunnerTerminalOutcome,
    receive_runner_document,
    send_runner_document,
)


READY_SCHEMA_ID = "magnet.g01.runner.ready.v1"
PREDICT_REQUEST_SCHEMA_ID = "magnet.g01.runner.predict.request.v1"
PREDICT_RESPONSE_SCHEMA_ID = "magnet.g01.runner.predict.response.v1"
PREDICT_REJECTED_SCHEMA_ID = "magnet.g01.runner.predict.rejected.v1"
PREDICT_FAILED_SCHEMA_ID = "magnet.g01.runner.predict.failed.v1"
MAX_REQUEST_ID = 2**63 - 1

# G01's decimal-text results can be substantially larger than E02's generated
# candidates. This caps wire bodies and received frame-body allocation, not graphs or
# outbound serialization; worker output usability and pre-write size checks
# are separate requirements.
MAX_FRAME_BYTES = 1_048_576
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?")


def encode_model_input(value: ForwardInput) -> dict[str, JsonValue]:
    """Project an exact ForwardInput without revalidating or changing strings."""

    if type(value) is not ForwardInput:
        raise TypeError(
            "Cannot encode G01 prediction input: a ForwardInput value is required."
        )
    return {
        "smiles": value.smiles,
        "h_solvent": value.h_solvent,
        "c_solvent": value.c_solvent,
    }


def decode_model_input(value: JsonValue) -> ForwardInput:
    """Decode the exact wire shape through the authoritative input constructor.

    Wrong containers raise TypeError; missing or extra fields raise ValueError.
    Constructor errors propagate unchanged, without exposing received values.
    """

    if type(value) is not dict:
        raise TypeError("Cannot decode G01 prediction input: an object is required.")
    if set(value) != {"smiles", "h_solvent", "c_solvent"}:
        raise ValueError(
            "Cannot decode G01 prediction input: an object containing exactly "
            "smiles, h_solvent and c_solvent is required."
        )
    return ForwardInput(
        smiles=value["smiles"],
        h_solvent=value["h_solvent"],
        c_solvent=value["c_solvent"],
    )


def validate_ready_document(document: JsonValue) -> None:
    """Validate the loaded worker's exact readiness frame."""

    if type(document) is not dict or set(document) != {"schema_id"}:
        raise RunnerSessionError(
            "Cannot accept G01 readiness: the readiness document must contain only schema_id."
        )
    if document["schema_id"] != READY_SCHEMA_ID:
        raise RunnerSessionError(
            "Cannot accept G01 readiness: schema_id must identify the G01 ready contract."
        )


def validate_predict_request(value: JsonValue) -> dict[str, JsonValue]:
    """Validate one prediction envelope and its authoritative typed input.

    Input constructor errors remain native; this establishes wire structure,
    not loaded-model admission or a worker terminal outcome.
    """

    if type(value) is not dict or set(value) != {"schema_id", "request_id", "model_input"}:
        raise RunnerSessionError(
            "Cannot accept G01 prediction request: the request must contain exactly "
            "schema_id, request_id and model_input."
        )
    if value["schema_id"] != PREDICT_REQUEST_SCHEMA_ID:
        raise RunnerSessionError(
            "Cannot accept G01 prediction request: schema_id must identify "
            "the G01 predict request contract."
        )
    request_id = value["request_id"]
    if type(request_id) is not int or not 0 <= request_id <= MAX_REQUEST_ID:
        raise RunnerSessionError(
            "Cannot accept G01 prediction request: request_id must be a built-in integer "
            "from 0 through 9223372036854775807."
        )
    decode_model_input(value["model_input"])
    return value


def validate_predict_response(
    response: JsonValue,
    request: JsonValue,
    /,
) -> RunnerTerminalOutcome:
    """Classify one exact response correlated to the sent request snapshot.

    Malformed responses raise RunnerSessionError; request-input errors remain
    native. Valid terminal outcomes do not decide boot reuse or retirement;
    the model-specific owner does.
    """

    request_json = validate_predict_request(request)
    if type(response) is not dict:
        raise RunnerSessionError(
            "Cannot accept G01 prediction response: an object is required."
        )
    schema_id = response.get("schema_id")
    if schema_id not in (
        PREDICT_RESPONSE_SCHEMA_ID, PREDICT_REJECTED_SCHEMA_ID, PREDICT_FAILED_SCHEMA_ID,
    ):
        raise RunnerSessionError(
            "Cannot accept G01 prediction response: schema_id must identify a G01 "
            "success, rejection or execution-failure contract."
        )
    if schema_id == PREDICT_RESPONSE_SCHEMA_ID:
        expected_fields = {"schema_id", "request_id", "result"}
    else:
        expected_fields = {"schema_id", "request_id", "diagnostic"}
    if set(response) != expected_fields:
        raise RunnerSessionError(
            "Cannot accept G01 prediction response: success must contain exactly "
            "schema_id, request_id and result; rejection or execution failure "
            "must contain exactly schema_id, request_id and diagnostic."
        )
    if (
        type(response["request_id"]) is not int
        or response["request_id"] != request_json["request_id"]
    ):
        raise RunnerSessionError(
            "Cannot accept G01 prediction response: request_id must be the same "
            "built-in integer as in the sent request."
        )
    if schema_id == PREDICT_RESPONSE_SCHEMA_ID:
        _validate_prediction_result(
            response["result"],
            model_input=cast(dict[str, JsonValue], request_json["model_input"]),
        )
        return RunnerTerminalOutcome.SUCCEEDED
    if not is_failure_message(response["diagnostic"]):
        raise RunnerSessionError(
            "Cannot accept G01 prediction response: diagnostic must be nonempty UTF-8 "
            "text of at most 1024 characters and contain no NUL."
        )
    if schema_id == PREDICT_REJECTED_SCHEMA_ID:
        return RunnerTerminalOutcome.REQUEST_REJECTED
    return RunnerTerminalOutcome.EXECUTION_FAILED


def _validate_prediction_result(
    result: JsonValue,
    *,
    model_input: dict[str, JsonValue],
) -> None:
    """Check row structure without parsing chemistry or recoding numeric text."""

    if type(result) is not dict or set(result) != {
        "projected_atom_mapped_cxsmiles", "h_atom_indices", "h_shifts_ppm",
        "h_reported_j_candidates_hz", "h_reported_j_count_probabilities",
        "h_multiplicity", "c_atom_indices", "c_shifts_ppm",
    }:
        raise RunnerSessionError(
            "Cannot accept G01 prediction result: result must contain exactly "
            "the eight ForwardResult fields."
        )
    cxsmiles = result["projected_atom_mapped_cxsmiles"]
    if type(cxsmiles) is not str or not cxsmiles:
        raise RunnerSessionError(
            "Cannot accept G01 prediction result: projected_atom_mapped_cxsmiles "
            "must be nonempty text."
        )
    h_count = _require_atom_indices(
        result["h_atom_indices"], field="h_atom_indices",
        requested=model_input["h_solvent"] is not None,
    )
    c_count = _require_atom_indices(
        result["c_atom_indices"], field="c_atom_indices",
        requested=model_input["c_solvent"] is not None,
    )
    _require_decimal_vector(result["h_shifts_ppm"], count=h_count, field="h_shifts_ppm")
    _require_decimal_vector(result["c_shifts_ppm"], count=c_count, field="c_shifts_ppm")
    for field, width in (
        ("h_reported_j_candidates_hz", 8), ("h_reported_j_count_probabilities", 9),
    ):
        rows = result[field]
        if type(rows) is not list or len(rows) != h_count:
            raise RunnerSessionError(
                f"Cannot accept G01 prediction result: {field} must contain "
                f"exactly {h_count} hydrogen rows."
            )
        for row in rows:
            _require_decimal_vector(row, count=width, field=f"{field} rows")
    labels = result["h_multiplicity"]
    if (
        type(labels) is not list or len(labels) != h_count
        or any(type(label) is not str for label in labels)
    ):
        raise RunnerSessionError(
            f"Cannot accept G01 prediction result: h_multiplicity must contain "
            f"exactly {h_count} string labels."
        )


def _require_atom_indices(value: JsonValue, *, field: str, requested: bool) -> int:
    """Return the row count for ordered indices and the requested-head state."""

    reason = (
        f"Cannot accept G01 prediction result: {field} must be a list of strictly "
        "increasing, nonnegative built-in integer atom indices."
    )
    if type(value) is not list:
        raise RunnerSessionError(reason)
    previous = -1
    for index in value:
        if type(index) is not int or index <= previous:
            raise RunnerSessionError(reason)
        previous = index
    if requested and not value:
        raise RunnerSessionError(
            f"Cannot accept G01 prediction result: requested {field} must "
            "contain at least one atom index."
        )
    if not requested and value:
        raise RunnerSessionError(
            f"Cannot accept G01 prediction result: unrequested {field} must be empty."
        )
    return len(value)


def _require_decimal_vector(value: JsonValue, *, count: int, field: str) -> None:
    """Require aligned fixed-decimal strings, without a binary-float conversion."""

    if type(value) is not list or len(value) != count or any(
        type(item) is not str or item == "-0" or _DECIMAL.fullmatch(item) is None
        for item in value
    ):
        raise RunnerSessionError(
            f"Cannot accept G01 prediction result: {field} must contain exactly "
            f"{count} canonical fixed decimal strings."
        )


def receive_document(connection: socket.socket) -> JsonValue:
    """Receive one canonical-JSON document with the G01 wire-body cap."""

    return receive_runner_document(connection, maximum_frame_bytes=MAX_FRAME_BYTES)


def send_document(connection: socket.socket, document: JsonValue) -> None:
    """Send one complete canonical-JSON document with the G01 wire-body cap."""

    send_runner_document(connection, document, maximum_frame_bytes=MAX_FRAME_BYTES)
