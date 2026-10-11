"""Exercise G01's private session composition with one checkpoint-backed boot.

Adapt E02's dependency-light probe for independent H/C prediction requests,
rejection and reuse. Atom correspondence must remain stable; numerical parity
and CUDA repeatability are separate proofs, not inferred from valid frames.
"""

from __future__ import annotations

import socket
from time import monotonic
from typing import cast

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.canonical_json import JsonValue
from magnet_provider.runner_session import (
    RunnerTerminalOutcome, abandon_runner_socket, open_ready_runner_session,
)
from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_SOCKET_PATH
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_FRAME_BYTES, PREDICT_REQUEST_SCHEMA_ID,
    encode_model_input, receive_document, send_document,
    validate_predict_response, validate_ready_document,
)


def main() -> None:
    """Attach once, exercise the loaded session, then signal owner closure."""

    started = monotonic()
    connection = open_ready_runner_session(
        RUNNER_SOCKET_PATH,
        startup_deadline=started + 45,
        maximum_frame_bytes=MAX_FRAME_BYTES,
        validate_ready=validate_ready_document,
    )
    try:
        print(f"G01 attachment/readiness elapsed: {monotonic() - started:.3f} s", flush=True)
        # This bounds individual socket operations. The host proof harness owns
        # the ten-minute deadline for the complete probe.
        connection.settimeout(180)
        _check(connection)
    finally:
        abandon_runner_socket(connection)
    print("G01 repeated H/C/joint prediction, rejection and reuse OK", flush=True)


def _check(connection: socket.socket) -> None:
    """Keep one owner through repeated valid requests and loaded rejections."""

    inputs = (
        ForwardInput("CCO", "CDCl3", None),
        ForwardInput("CCO", None, "DMSO-d6"),
        ForwardInput("CCO", "CDCl3", "DMSO-d6"),
    )
    results = [_predict(connection, value, request_id=index) for index, value in enumerate(inputs, 1)]
    joint = results[-1]
    for single, index_field in zip(results[:2], ("h_atom_indices", "c_atom_indices")):
        if (
            single["projected_atom_mapped_cxsmiles"] != joint["projected_atom_mapped_cxsmiles"]
            or single[index_field] != joint[index_field]
        ):
            raise AssertionError("Cannot complete G01 runner check: single-head and joint atom correspondence differ.")
    for index, (value, baseline) in enumerate(zip(inputs, results), len(inputs) + 1):
        repeated = _predict(connection, value, request_id=index)
        _require_correspondence(repeated, baseline, request_id=index)

    request_id = 2 * len(inputs) + 1
    for rejected in (
        ForwardInput("CCO", "not-in-loaded-vocabulary", None),
        ForwardInput("not-a-valid-smiles", "CDCl3", None),
    ):
        response, outcome = _exchange(connection, rejected, request_id=request_id)
        if outcome is not RunnerTerminalOutcome.REQUEST_REJECTED:
            raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: loaded input rejection was not returned.")
        request_id += 1
        reused = _predict(connection, inputs[-1], request_id=request_id)
        _require_correspondence(reused, joint, request_id=request_id)
        request_id += 1


def _exchange(
    connection: socket.socket, value: ForwardInput, *, request_id: int,
) -> tuple[dict[str, JsonValue], RunnerTerminalOutcome]:
    """Validate the terminal frame against the exact sent request snapshot."""

    request = {
        "schema_id": PREDICT_REQUEST_SCHEMA_ID,
        "request_id": request_id,
        "model_input": encode_model_input(value),
    }
    send_document(connection, request)
    response = receive_document(connection)
    outcome = validate_predict_response(response, request)
    return cast(dict[str, JsonValue], response), outcome


def _predict(
    connection: socket.socket, value: ForwardInput, *, request_id: int,
) -> dict[str, JsonValue]:
    """Require success without printing returned predictions or diagnostics."""

    response, outcome = _exchange(connection, value, request_id=request_id)
    if outcome is not RunnerTerminalOutcome.SUCCEEDED:
        raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: prediction did not succeed.")
    return cast(dict[str, JsonValue], response["result"])


def _require_correspondence(
    actual: dict[str, JsonValue], baseline: dict[str, JsonValue], *, request_id: int,
) -> None:
    """Compare graph identity, not numerical stability across executions."""

    if any(actual[field] != baseline[field] for field in (
        "projected_atom_mapped_cxsmiles", "h_atom_indices", "c_atom_indices",
    )):
        raise AssertionError(f"Cannot complete G01 runner check at request {request_id}: projected atom correspondence changed within one boot.")


if __name__ == "__main__":
    main()
