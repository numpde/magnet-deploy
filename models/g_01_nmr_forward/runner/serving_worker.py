"""Serve one loaded G01 predictor on an inherited private owner session.

Provenance: E02's load-once worker, terminal statuses and shared framing.
Adaptation: predict independent H/C heads and project the native result to
decimal-text wire values. Native inference owns chemistry and atom ordering;
this worker owns disclosure, transmission and retirement after execution failure.
The shared supervisor fences owner loss; Docker owns container replacement.
"""

from __future__ import annotations

import argparse
from dataclasses import fields
from decimal import Decimal
from itertools import chain
import logging
import os
from pathlib import Path
import socket
import traceback
from typing import cast

from omegaconf import OmegaConf
from rdkit import rdBase
import torch

from magnet.stairway.g_01_nmr_forward.predict import (
    ForwardInference, ForwardResult, ModelInputRejected,
)
from magnet_provider.canonical_json import (
    CanonicalJsonTypeError, CanonicalJsonValueError, JsonValue,
)
from magnet_provider.diagnostic_text import diagnostic_text, exception_diagnostic
from magnet_provider.runner_session import RunnerSessionClosed, RunnerSessionError
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    PREDICT_FAILED_SCHEMA_ID, PREDICT_REJECTED_SCHEMA_ID,
    PREDICT_RESPONSE_SCHEMA_ID, READY_SCHEMA_ID,
    decode_model_input, receive_document, send_document,
    validate_predict_request, validate_predict_response,
)


EXECUTION_FAILURE_STATUS = 70
EXECUTION_DEVICES = ("cpu", "cuda:0")
_COMPONENT_ROOT = Path("/opt/g01")
_LOGGER = logging.getLogger("magnet_runner.worker")
_LOGGER.addHandler(logging.NullHandler())


class ServingExecutionError(RuntimeError):
    """Carry a worker-authored projection reason admitted for publication.

    Other native, protocol and encoding exceptions retain their own type and
    attributed explanation. Causes of this reviewed projection error remain
    available as redacted operator evidence.
    """


def serve(connection: socket.socket, *, device: str) -> int:
    """Load once before readiness; retire after an execution or output fault.

    The image entrypoint owns source/artifact verification. Startup failure
    emits no readiness. Caller rejection keeps this boot reusable; transport
    failure escapes to terminal cleanup without a second response.
    """

    _LOGGER.info("event=model_loading")
    try:
        inference = _load_inference(device=device)
        _require_loaded_device(inference, expected=torch.device(device))
    except Exception as error:
        # Startup handles trusted image artifacts before accepting caller input.
        # Its cause is operator evidence; startup emits no failure frame.
        _LOGGER.error(
            "Cannot start G01 prediction worker: model loading or device verification failed; "
            "error_type=%s; no readiness was sent. Failure evidence: %s",
            type(error).__name__, _operator_failure_evidence(error),
        )
        return 1
    return _serve_loaded(connection, inference=inference)


def _load_inference(*, device: str) -> ForwardInference:
    """Consume the image's trusted checkpoint and unchanged paired config."""

    return ForwardInference.from_checkpoint(
        checkpoint_path=_COMPONENT_ROOT / "runner/release/checkpoint.pt",
        config=OmegaConf.load(_COMPONENT_ROOT / "runner/release/config.yaml"),
        device=device,
    )


def _require_loaded_device(inference: ForwardInference, *, expected: torch.device) -> None:
    """Require the selected device for the model and every parameter/buffer."""

    if inference.device != expected or any(
        tensor.device != expected
        for tensor in chain(inference.model.parameters(), inference.model.buffers())
    ):
        raise ValueError(
            "Cannot start G01 prediction worker: loaded model state does not use the selected device."
        )


def _serve_loaded(connection: socket.socket, *, inference: ForwardInference) -> int:
    """Process requests serially; never reuse a boot after an execution fault."""

    send_document(connection, {"schema_id": READY_SCHEMA_ID})
    _LOGGER.info("event=model_ready")
    while True:
        request = validate_predict_request(receive_document(connection))
        request_id = cast(int, request["request_id"])
        value = decode_model_input(request["model_input"])
        _LOGGER.info("event=request_received request_id=%d", request_id)
        try:
            # RDKit may echo private SMILES on its native stderr path. The
            # worker has one serial prediction caller, so scoped blocking does
            # not suppress a concurrent request's diagnostic evidence.
            with rdBase.BlockLogs():
                result = inference.predict(value)
        except ModelInputRejected as error:
            # The reviewed native rejection owns publishable outer text; its
            # chained molecular cause can contain private SMILES.
            send_document(connection, {
                "schema_id": PREDICT_REJECTED_SCHEMA_ID,
                "request_id": request_id,
                "diagnostic": diagnostic_text(str(error)),
            })
            _LOGGER.info("event=request_rejected request_id=%d", request_id)
            continue
        except Exception as error:
            return _finish_failure(connection, request_id=request_id, phase="prediction", error=error)

        try:
            response: dict[str, JsonValue] = {
                "schema_id": PREDICT_RESPONSE_SCHEMA_ID,
                "request_id": request_id, "result": _result_document(result),
            }
            validate_predict_response(response, request)
        except Exception as error:
            return _finish_failure(connection, request_id=request_id, phase="projection", error=error)
        try:
            send_document(connection, response)
        except (CanonicalJsonTypeError, CanonicalJsonValueError, RunnerSessionError) as error:
            # These failures occur while preparing the complete frame, before
            # sendall. Socket errors must escape: success bytes may be partial,
            # so sending a failure document would corrupt the owner session.
            return _finish_failure(connection, request_id=request_id, phase="encoding", error=error)
        _LOGGER.info("event=request_succeeded request_id=%d", request_id)


def _result_document(result: ForwardResult) -> dict[str, JsonValue]:
    """Preserve every native field's role before decimal-text conversion."""

    if type(result) is not ForwardResult:
        raise ServingExecutionError("Cannot return NMR predictions: the model returned an unsupported result format.")
    if type(result.projected_atom_mapped_cxsmiles) is not str:
        raise ServingExecutionError("Cannot return atom correspondence: the returned molecular structure is not text.")
    document = {
        "projected_atom_mapped_cxsmiles": result.projected_atom_mapped_cxsmiles,
        "h_atom_indices": _native_vector(result.h_atom_indices, element_type=int),
        "h_shifts_ppm": _decimal_vector(result.h_shifts_ppm),
        "h_reported_j_candidates_hz": _decimal_rows(result.h_reported_j_candidates_hz),
        "h_reported_j_count_probabilities": _decimal_rows(result.h_reported_j_count_probabilities),
        "h_multiplicity": _native_vector(result.h_multiplicity, element_type=str),
        "c_atom_indices": _native_vector(result.c_atom_indices, element_type=int),
        "c_shifts_ppm": _decimal_vector(result.c_shifts_ppm),
    }
    # Native additions need an explicit wire decision; never silently omit them.
    if set(document) != {field.name for field in fields(result)}:
        raise ServingExecutionError("Cannot return NMR predictions: the model output does not match the result fields this service supports.")
    return document


def _native_vector(value: object, *, element_type: type) -> list[JsonValue]:
    """Preserve native index/label tuples without erasing element types."""

    if type(value) is not tuple or any(type(item) is not element_type for item in value):
        raise ServingExecutionError("Cannot return atom indices or multiplicity labels: the model returned them in an unsupported format.")
    return list(value)


def _decimal_vector(value: object) -> list[JsonValue]:
    """Convert a native float tuple, not an already formatted wire vector."""

    if type(value) is not tuple:
        raise ServingExecutionError("Cannot return predicted numerical values: the model returned them in an unsupported format.")
    return [_decimal_float(item) for item in value]


def _decimal_rows(value: object) -> list[JsonValue]:
    """Convert each native numerical row without changing row structure."""

    if type(value) is not tuple:
        raise ServingExecutionError("Cannot return J candidates or count probabilities: the model returned them in an unsupported format.")
    return [_decimal_vector(row) for row in value]


def _decimal_float(value: object) -> str:
    """Expand only finite native floats into canonical fixed decimal text.

    E02's Decimal(str(value)) policy expands the shortest round-tripping float
    spelling into fixed notation without clipping or renormalizing predictions.
    Negative zero uses the shared canonical zero spelling.
    """

    if type(value) is not float:
        raise ServingExecutionError("Cannot return a predicted numerical value: it has an unsupported format.")
    decimal = Decimal(str(value))
    if not decimal.is_finite():
        raise ServingExecutionError("Cannot return NMR predictions: a predicted value is not a number (NaN) or is infinite.")
    rendered = format(decimal, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered == "-0" else rendered


def _operator_failure_evidence(error: Exception) -> str:
    """Keep traceback and chain evidence without locals or executable controls."""

    trace = traceback.TracebackException.from_exception(error, capture_locals=False)
    return diagnostic_text("".join(trace.format(chain=True)), maximum_chars=8192)


def _finish_failure(connection: socket.socket, *, request_id: int, phase: str, error: Exception) -> int:
    """Publish a bounded worker explanation and retain fuller operator evidence."""

    if isinstance(error, ServingExecutionError):
        diagnostic = diagnostic_text(str(error))
    else:
        diagnostic = diagnostic_text(
            f"Cannot return an NMR prediction. G01 worker reported during {phase}: " + exception_diagnostic(error, maximum_chars=4096),
        )
    _LOGGER.error(
        "Cannot complete G01 prediction: request_id=%d phase=%s error_type=%s; "
        "this worker boot is retiring. %s Failure evidence: %s",
        request_id, phase, type(error).__name__, diagnostic,
        _operator_failure_evidence(error),
    )
    send_document(connection, {
        "schema_id": PREDICT_FAILED_SCHEMA_ID,
        "request_id": request_id, "diagnostic": diagnostic,
    })
    return EXECUTION_FAILURE_STATUS


def main() -> int:
    """Close the inherited session and report its terminal process status.

    Owner closure returns 72, classified execution failure 70, and startup or
    unexpected failure 1. Session failures retain redacted operator evidence;
    no further response is sent because a previous frame may be partial.
    """

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s", force=True)
    logging.getLogger("magnet_runner").setLevel(logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--session-fd", type=int, required=True)
    parser.add_argument("--lease-fd", type=int, required=True)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--device", choices=EXECUTION_DEVICES, required=True)
    arguments = parser.parse_args()
    # Keep the inherited lease open through process exit, without passing it to later execs.
    os.set_inheritable(arguments.lease_fd, False)
    try:
        with socket.socket(fileno=arguments.session_fd) as connection:
            return serve(connection, device=arguments.device)
    except RunnerSessionClosed:
        return 72
    except Exception as error:
        _LOGGER.error(
            "Cannot continue G01 prediction worker: session handling failed; "
            "this worker is exiting. error_type=%s; Failure evidence: %s",
            type(error).__name__, _operator_failure_evidence(error),
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
