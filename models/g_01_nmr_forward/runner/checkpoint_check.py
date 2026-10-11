"""Witness native-to-wire fidelity during one supervised checkpoint worker boot.

Only the runtime-check overlay selects this instrumented worker. Scoped hooks
observe the original deserialization and prediction calls without adding calls
or changing their results. The socket adapter checks the actual prepared frame
in memory, then forwards those exact bytes once. This proves transmission
fidelity, not scientific accuracy or agreement between separate predictions.
"""

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, fields
from decimal import Decimal
import io
import logging
import math
from types import SimpleNamespace
from unittest.mock import patch

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet.stairway.g_01_nmr_forward.predict import ForwardInference, ForwardResult, ModelInputRejected
from magnet_provider.runner_session import RunnerSessionClosed, RunnerSessionError
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_REQUEST_ID, PREDICT_REJECTED_SCHEMA_ID, PREDICT_RESPONSE_SCHEMA_ID,
    READY_SCHEMA_ID, decode_model_input, receive_document,
    validate_predict_response, validate_ready_document,
)
from runner import serving_worker as worker


_LOGGER = logging.getLogger("magnet_runner.checkpoint_check")
_LOGGER.addHandler(logging.NullHandler())
_RESULT_FIELDS = frozenset({
    "projected_atom_mapped_cxsmiles", "h_atom_indices", "h_shifts_ppm",
    "h_reported_j_candidates_hz", "h_reported_j_count_probabilities",
    "h_multiplicity", "c_atom_indices", "c_shifts_ppm",
})


@dataclass
class _RequestObservation:
    """Keep one received request snapshot and its original native invocation."""

    request: dict
    calls: int = 0
    value: ForwardInput | None = None
    result: ForwardResult | None = None
    rejected: bool = False


class _FrameReader:
    """Let the shared decoder read buffered outbound bytes, not the owner port."""

    def __init__(self, frame: bytes):
        self.buffer = io.BytesIO(frame)

    def recv(self, size: int) -> bytes:
        return self.buffer.read(size)

    def gettimeout(self):
        return None


class _CheckpointWitness:
    """Own observation state for the worker's single serial session."""

    def __init__(self):
        self.checkpoint_loads = 0
        self.ready = False
        self.unsolicited_calls = 0
        self.active: _RequestObservation | None = None

    def _fail(self, reason: str) -> None:
        """Publish only authored reasons and a validated, bounded request ID.

        AssertionError deliberately escapes the worker's pre-write encoding
        catch: an outbound witness defect is neither owner EOF nor a model
        rejection, and must not trigger a second terminal frame.
        """

        request_id = self.active.request.get("request_id") if self.active else None
        correlation = (
            f" request_id={request_id};"
            if type(request_id) is int and 0 <= request_id <= MAX_REQUEST_ID else ""
        )
        message = f"Cannot forward G01 diagnostic output:{correlation} {reason}"
        _LOGGER.error(message)
        raise AssertionError(message) from None

    def observe_request(self, request) -> None:
        """Detach the received JSON snapshot before downstream code can mutate it."""

        if self.active is not None:
            self._fail("the preceding request has no successfully forwarded response.")
        self.active = _RequestObservation(deepcopy(request))

    def observe_prediction(self, value) -> None:
        """Record calls without raising inside the worker's native-prediction catch."""

        if self.active is not None:
            self.active.calls += 1
            self.active.value = value
        else:
            self.unsolicited_calls += 1

    def check_frame(self, frame: bytes) -> bool:
        """Check one complete prepared frame; return whether it is readiness.

        Decode failures here concern outbound buffered bytes. In particular,
        buffered EOF must not masquerade as the real owner's socket closure.
        """

        reader = _FrameReader(frame)
        if self.unsolicited_calls:
            self._fail("native prediction was called without an active received request.")
        try:
            document = receive_document(reader)
            if reader.recv(1):
                self._fail("the prepared frame contains trailing bytes.")
            if type(document) is dict and document.get("schema_id") == READY_SCHEMA_ID:
                validate_ready_document(document)
                if self.ready or self.active is not None or self.checkpoint_loads != 1:
                    self._fail("readiness requires exactly one checkpoint load and no active request or earlier readiness.")
                return True
            if not self.ready or self.checkpoint_loads != 1 or self.active is None:
                self._fail("a response requires readiness, exactly one checkpoint load and an active request.")
            validate_predict_response(document, self.active.request)
        except (RunnerSessionClosed, RunnerSessionError, TypeError, ValueError):
            self._fail("the prepared frame is not one valid, correlated G01 document.")

        observation = self.active
        if observation.calls != 1 or type(observation.value) is not ForwardInput:
            self._fail("each response requires exactly one original native prediction call.")
        if observation.value != decode_model_input(observation.request["model_input"]):
            self._fail("the native prediction input differs from the received request.")
        if (document["schema_id"] == PREDICT_REJECTED_SCHEMA_ID) != observation.rejected:
            self._fail("the prepared rejection classification differs from the original native outcome.")
        if document["schema_id"] == PREDICT_RESPONSE_SCHEMA_ID:
            self._check_result(document["result"], observation.result)
        elif document["schema_id"] == PREDICT_REJECTED_SCHEMA_ID and observation.result is not None:
            self._fail("a rejected prediction unexpectedly retained a native result.")
        return False

    def _check_result(self, wire: dict, native: ForwardResult) -> None:
        """Compare all eight roles independently of the worker's projection helper."""

        if type(native) is not ForwardResult or {field.name for field in fields(native)} != _RESULT_FIELDS:
            self._fail("every native result field needs an explicit fidelity check.")
        field = "projected_atom_mapped_cxsmiles"
        if type(native.projected_atom_mapped_cxsmiles) is not str or wire[field] != native.projected_atom_mapped_cxsmiles:
            self._fail(f"{field} differs from the original native result.")
        for field, element_type in (
            ("h_atom_indices", int), ("c_atom_indices", int), ("h_multiplicity", str),
        ):
            value = getattr(native, field)
            if type(value) is not tuple or any(type(item) is not element_type for item in value) or tuple(wire[field]) != value:
                self._fail(f"{field} differs from the original native result or its native element types.")
        for field in ("h_shifts_ppm", "c_shifts_ppm"):
            self._check_decimals(wire[field], getattr(native, field), field=field)
        for field in ("h_reported_j_candidates_hz", "h_reported_j_count_probabilities"):
            rows = getattr(native, field)
            if type(rows) is not tuple or len(rows) != len(wire[field]):
                self._fail(f"{field} differs from the original native row structure.")
            for wire_row, native_row in zip(wire[field], rows, strict=True):
                self._check_decimals(wire_row, native_row, field=field)

    def _check_decimals(self, wire: list, native: tuple, *, field: str) -> None:
        """Compare exact decimals of native float spellings, not recoded floats."""

        if type(native) is not tuple or len(native) != len(wire):
            self._fail(f"{field} differs from the original native vector structure.")
        for encoded, value in zip(wire, native, strict=True):
            if type(value) is not float or not math.isfinite(value) or Decimal(encoded) != Decimal(str(value)):
                self._fail(f"{field} differs from the original native numerical values.")

    def forwarded(self, *, ready: bool) -> None:
        """Advance state only after the underlying sendall returns successfully."""

        if ready:
            self.ready = True
            _LOGGER.info("event=checkpoint_witness_ready checkpoint_loads=1")
        else:
            _LOGGER.info("event=native_frame_verified request_id=%d", self.active.request["request_id"])
            self.active = None


class _WitnessSocket:
    """Delegate real input and lifetime; inspect each output before its sole send."""

    def __init__(self, connection, witness: _CheckpointWitness):
        self.connection = connection
        self.witness = witness

    def recv(self, size: int) -> bytes:
        return self.connection.recv(size)

    def gettimeout(self):
        return self.connection.gettimeout()

    def sendall(self, frame: bytes) -> None:
        ready = self.witness.check_frame(frame)
        # A transport failure may have sent a prefix. Propagate it unchanged;
        # never retry, clear the observation or send another terminal frame.
        self.connection.sendall(frame)
        self.witness.forwarded(ready=ready)

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, *arguments):
        return self.connection.__exit__(*arguments)


def main() -> int:
    """Run the original worker with scoped observation, restoring every hook."""

    witness = _CheckpointWitness()
    original_predict = ForwardInference.predict
    original_load = worker.torch.load
    original_receive = worker.receive_document
    original_socket = worker.socket.socket

    def predict(inference, value):
        witness.observe_prediction(value)
        try:
            result = original_predict(inference, value)
        except ModelInputRejected:
            if witness.active is not None:
                witness.active.rejected = True
            raise
        if witness.active is not None:
            witness.active.result = result
        return result

    def load(*arguments, **keywords):
        witness.checkpoint_loads += 1
        return original_load(*arguments, **keywords)

    def receive(connection):
        request = original_receive(connection)
        witness.observe_request(request)
        return request

    def socket_factory(*arguments, **keywords):
        return _WitnessSocket(original_socket(*arguments, **keywords), witness)

    # Rebind only the worker's socket-module reference, never the process-wide
    # socket factory. This worker has one serial caller under its supervisor.
    with ExitStack() as hooks:
        hooks.enter_context(patch.object(ForwardInference, "predict", predict))
        hooks.enter_context(patch.object(worker.torch, "load", load))
        hooks.enter_context(patch.object(worker, "receive_document", receive))
        hooks.enter_context(patch.object(worker, "socket", SimpleNamespace(socket=socket_factory)))
        return worker.main()


if __name__ == "__main__":
    raise SystemExit(main())
