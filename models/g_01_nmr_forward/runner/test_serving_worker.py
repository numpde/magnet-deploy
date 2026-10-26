"""Check G01 worker projection, disclosure and terminal session behavior.

Provenance: E02's native-worker unittest and socket-pair fixtures.
Adaptation: a tiny real G01 model exercises inference without a checkpoint;
loader mocks prove call ownership, not release deserialization or accuracy.
Real checkpoint and supervisor proofs belong to the assembled runner lane.
"""

from contextlib import contextmanager, suppress
from dataclasses import fields, make_dataclass, replace
import math
import fcntl
import os
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from omegaconf import OmegaConf
from rdkit import Chem
import torch

from magnet.mol.pyg_tools import BOND_VOCAB_SIZES_TOTAL
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet.stairway.g_01_nmr_forward.model.model import ForwardModel
from magnet.stairway.g_01_nmr_forward.predict import ForwardInference, ForwardResult, ModelInputRejected
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS, truncate_failure_message
from magnet_provider.runner_session import RunnerSessionClosed, RunnerTerminalOutcome
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_FRAME_BYTES, PREDICT_FAILED_SCHEMA_ID, PREDICT_REQUEST_SCHEMA_ID,
    READY_SCHEMA_ID, encode_model_input, receive_document, send_document,
    validate_predict_response,
)
from runner import serving_worker as worker


_PRIVATE = "private_g01_918273"


def _inference():
    """Build a synthetic CPU model through the real G01 constructors."""

    config = OmegaConf.create({
        "gnn": {
            "edge_in_dim": BOND_VOCAB_SIZES_TOTAL, "hidden_dim": 8,
            "num_layers": 1, "dropout": 0.0, "do_rmsnorm_per_node": True,
            "layer_readout": "learned_softmax",
        },
        "solvent_vocab_size": 2, "mult_vocab_size": 2,
    })
    return ForwardInference(
        model=ForwardModel(config).eval(), device=torch.device("cpu"),
        hydrogen_view="explicit", max_graph_atoms=160,
        solvent_ids={"CDCl3": 1}, mult_labels=("s",),
    )


def _request(request_id=1, *, h="CDCl3", c="CDCl3", smiles="CO"):
    """Use the real typed request codec; no fixture bypasses input rules."""

    return {
        "schema_id": PREDICT_REQUEST_SCHEMA_ID, "request_id": request_id,
        "model_input": encode_model_input(ForwardInput(smiles, h, c)),
    }


def _capture_stderr(operation):
    """Capture native fd-2 output and restore it even if the operation raises."""

    with tempfile.TemporaryFile() as captured:
        saved = os.dup(2)
        try:
            os.dup2(captured.fileno(), 2)
            result = operation()
        finally:
            os.dup2(saved, 2)
            os.close(saved)
        captured.seek(0)
        return result, captured.read().decode("utf-8")


class ServingWorkerTests(unittest.TestCase):
    def setUp(self):
        self.lease = tempfile.TemporaryFile()
        self.addCleanup(self.lease.close)
        fcntl.flock(self.lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.inference = _inference()
        self.result = self.inference.predict(ForwardInput("CO", "CDCl3", "CDCl3"))

    @contextmanager
    def _session(self, inference):
        """Own one bounded test thread and both sockets through teardown."""

        client, server = socket.socketpair()
        client.settimeout(5)
        server.settimeout(5)
        statuses, errors, failures = [], [], []

        def serve():
            try:
                with server:
                    statuses.append(worker.serve(server, device="cpu"))
            except RunnerSessionClosed:
                pass  # Closing the test client is the intended end of a reusable boot.
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=serve, daemon=True)
        with patch.object(worker, "_load_inference", return_value=inference) as load:
            thread.start()
            try:
                self.assertEqual(receive_document(client), {"schema_id": READY_SCHEMA_ID})
                yield client, statuses, load
            except BaseException as error:
                failures.append(error)
            finally:
                with suppress(OSError):
                    client.shutdown(socket.SHUT_RDWR)
                client.close()
                thread.join(6)
                if thread.is_alive():
                    with suppress(OSError):
                        server.shutdown(socket.SHUT_RDWR)
                    thread.join(1)
                server.close()
                if thread.is_alive():
                    failures.append(AssertionError("Cannot finish G01 worker test: its thread is still running after socket shutdown and join."))
                failures.extend(errors)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("Cannot complete G01 worker test: multiple context or worker-thread failures need inspection.", failures)

    def _exchange(self, client, request):
        """Exercise real framing and classify the exact correlated response."""

        send_document(client, request)
        response = receive_document(client)
        return validate_predict_response(response, request), response

    def test_projection_preserves_every_native_field_and_float_round_trip(self):
        projected = worker._result_document(self.result)
        self.assertEqual(set(projected), {field.name for field in fields(self.result)})
        self.assertEqual(projected["projected_atom_mapped_cxsmiles"], self.result.projected_atom_mapped_cxsmiles)
        self.assertEqual(projected["h_atom_indices"], list(self.result.h_atom_indices))
        self.assertEqual(projected["c_atom_indices"], list(self.result.c_atom_indices))
        self.assertEqual(projected["h_multiplicity"], list(self.result.h_multiplicity))
        for field in ("h_shifts_ppm", "c_shifts_ppm"):
            self.assertEqual(tuple(map(float, projected[field])), getattr(self.result, field))
        for field in ("h_reported_j_candidates_hz", "h_reported_j_count_probabilities"):
            self.assertEqual(tuple(tuple(map(float, row)) for row in projected[field]), getattr(self.result, field))

    def test_decimal_spelling_preserves_finite_floats_and_normalizes_zero(self):
        for value in (0.0, -0.0, 1.0, -1.0, 1.5, 1e-100, 1e100,
                      math.nextafter(0.0, 1.0), sys.float_info.max, -sys.float_info.max):
            with self.subTest(value=value):
                encoded = worker._decimal_float(value)
                self.assertEqual(float(encoded), value)
                self.assertNotIn("e", encoded.lower())
                self.assertNotEqual(encoded, "-0")
                if "." in encoded:
                    self.assertFalse(encoded.endswith("0"))
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(worker.ServingExecutionError):
                worker._decimal_float(value)
        for value in (True, 1, "1"):
            with self.subTest(kind=type(value).__name__), self.assertRaises(worker.ServingExecutionError):
                worker._decimal_float(value)

    def test_malformed_native_field_types_are_not_laundered_into_wire_values(self):
        for field, value in (
            ("projected_atom_mapped_cxsmiles", 1.0),
            ("h_multiplicity", (1.0,) * len(self.result.h_atom_indices)),
            ("h_shifts_ppm", ("1",) * len(self.result.h_atom_indices)),
            ("c_atom_indices", (True,)), ("h_atom_indices", list(self.result.h_atom_indices)),
            ("h_reported_j_candidates_hz", (list(self.result.h_reported_j_candidates_hz[0]),)),
            ("c_shifts_ppm", (1,)),
        ):
            with self.subTest(field=field), self.assertRaises(worker.ServingExecutionError):
                worker._result_document(replace(self.result, **{field: value}))
        with self.assertRaises(worker.ServingExecutionError):
            worker._result_document(SimpleNamespace(**{field.name: getattr(self.result, field.name) for field in fields(self.result)}))

    def test_native_field_addition_cannot_be_silently_dropped(self):
        future_type = make_dataclass("FutureResult", [(field.name, field.type) for field in fields(ForwardResult)] + [("new_output", float)])
        future = future_type(**{field.name: getattr(self.result, field.name) for field in fields(self.result)}, new_output=1.0)
        with patch.object(worker, "ForwardResult", future_type), self.assertRaises(worker.ServingExecutionError):
            worker._result_document(future)

    def test_serve_loads_once_for_repeated_heads_rejection_and_reuse(self):
        with self._session(self.inference) as (client, statuses, load):
            for request_id, h, c in ((1, "CDCl3", None), (2, None, "CDCl3"), (3, "CDCl3", "CDCl3")):
                expected = self.inference.predict(ForwardInput("CO", h, c))
                for repeated_id in (request_id, request_id + 3):
                    request = _request(repeated_id, h=h, c=c)
                    outcome, response = self._exchange(client, request)
                    self.assertIs(outcome, RunnerTerminalOutcome.SUCCEEDED)
                    self.assertEqual(response["result"], worker._result_document(expected))
            outcome, _ = self._exchange(client, _request(7, h=None, c="unknown"))
            self.assertIs(outcome, RunnerTerminalOutcome.REQUEST_REJECTED)
            outcome, _ = self._exchange(client, _request(8))
            self.assertIs(outcome, RunnerTerminalOutcome.SUCCEEDED)
            self.assertEqual(load.call_count, 1)
        self.assertEqual(statuses, [])

    def test_native_nonfinite_multiplicity_is_execution_failure_and_retires(self):
        with self._session(self.inference) as (client, statuses, _):
            with torch.no_grad():
                self.inference.model.h_head[-1].bias[-1] = float("nan")
            self.assertTrue(torch.isnan(self.inference.model.h_head[-1].bias[-1]))
            with self.assertRaises(ValueError) as caught:
                self.inference.predict(ForwardInput("CO", "CDCl3", "CDCl3"))
            self.assertIs(type(caught.exception), ValueError)
            self.assertIn("h_mult_logits", str(caught.exception))
            outcome, _ = self._exchange(client, _request())
            self.assertIs(outcome, RunnerTerminalOutcome.EXECUTION_FAILED)
        self.assertEqual(statuses, [worker.EXECUTION_FAILURE_STATUS])

    def test_bad_projection_encoding_and_oversize_send_failure_before_success(self):
        for case, result in (
            ("native_type", replace(self.result, h_shifts_ppm=(_PRIVATE,) * len(self.result.h_atom_indices))),
            ("utf8", replace(self.result, projected_atom_mapped_cxsmiles="\ud800")),
            ("frame_cap", replace(self.result, projected_atom_mapped_cxsmiles="x" * (MAX_FRAME_BYTES + 1))),
        ):
            inference = SimpleNamespace(device=self.inference.device, model=self.inference.model, predict=lambda _: result)
            with self.subTest(case=case):
                with self.assertLogs("magnet_runner.worker", level="ERROR") as logs:
                    with self._session(inference) as (client, statuses, _):
                        outcome, response = self._exchange(client, _request())
                        self.assertIs(outcome, RunnerTerminalOutcome.EXECUTION_FAILED)
                        self.assertEqual(response["schema_id"], PREDICT_FAILED_SCHEMA_ID)
                if case == "native_type":
                    self.assertIn("Cannot return a predicted numerical value", response["diagnostic"])
                    self.assertIn("unsupported format", response["diagnostic"])
                    rendered = canonical_json_bytes(response).decode() + "\n".join(logs.output)
                    self.assertNotIn(_PRIVATE, rendered)
                    for fact in ("request_id=1", "phase=projection", "error_type=ServingExecutionError"):
                        self.assertIn(fact, rendered)
                self.assertEqual(statuses, [worker.EXECUTION_FAILURE_STATUS])

    def test_rdkit_stderr_and_private_causes_are_not_published_and_logs_restore(self):
        _, before = _capture_stderr(lambda: Chem.MolFromSmiles(_PRIVATE))
        self.assertIn(_PRIVATE, before)

        def reject(value):
            Chem.MolFromSmiles(value.smiles)
            raise ModelInputRejected("Cannot predict hydrogen: no eligible 1H atoms.") from ValueError(_PRIVATE)

        inference = SimpleNamespace(device=self.inference.device, model=self.inference.model, predict=reject)
        with self.assertLogs("magnet_runner.worker", level="INFO") as logs:
            with self._session(inference) as (client, statuses, _):
                exchange, stderr = _capture_stderr(lambda: self._exchange(client, _request(smiles=_PRIVATE)))
                outcome, response = exchange
                self.assertIs(outcome, RunnerTerminalOutcome.REQUEST_REJECTED)
                self.assertEqual(response["diagnostic"], "Cannot predict hydrogen: no eligible 1H atoms.")
            rendered = canonical_json_bytes(response).decode("utf-8") + stderr + "\n".join(logs.output)
            self.assertNotIn(_PRIVATE, rendered)
        self.assertEqual(statuses, [])
        _, after = _capture_stderr(lambda: Chem.MolFromSmiles(_PRIVATE))
        self.assertIn(_PRIVATE, after)

    def test_rejection_diagnostic_is_bounded_without_losing_reusable_boot(self):
        reason = "Cannot predict this input: " + "model constraint; " * MAX_FAILURE_MESSAGE_CHARS

        def reject(_):
            raise ModelInputRejected(reason)

        inference = SimpleNamespace(device=self.inference.device, model=self.inference.model, predict=reject)
        with self._session(inference) as (client, statuses, _):
            for request_id in (1, 2):
                outcome, response = self._exchange(client, _request(request_id))
                self.assertIs(outcome, RunnerTerminalOutcome.REQUEST_REJECTED)
                self.assertEqual(response["diagnostic"], truncate_failure_message(reason))
                self.assertEqual(len(response["diagnostic"]), MAX_FAILURE_MESSAGE_CHARS)
        self.assertEqual(statuses, [])

    def test_startup_failure_sends_no_readiness(self):
        wrong_device = replace(_inference(), device=torch.device("meta"))
        wrong_buffer = _inference()
        wrong_buffer.model.register_buffer("wrong_device", torch.empty(1, device="meta"))
        for inference, failure in ((None, ValueError("checkpoint layer shapes are incompatible; password=fixture-startup-secret; \x1b[31m")), (wrong_device, None), (wrong_buffer, None)):
            client, server = socket.socketpair()
            client.settimeout(5)
            with client, self.assertLogs("magnet_runner.worker", level="INFO") as logs:
                with server, patch.object(worker, "_load_inference", return_value=inference, side_effect=failure):
                    self.assertEqual(worker.serve(server, device="cpu"), 1)
                self.assertEqual(client.recv(1), b"")
                rendered = "\n".join(logs.output)
                self.assertIn("error_type=ValueError", rendered)
                self.assertIn("checkpoint layer shapes are incompatible" if failure else "loaded model state", rendered)
                self.assertNotIn("fixture-startup-secret", rendered)
                self.assertNotIn("\x1b", rendered)

    def test_unexpected_execution_reason_and_cause_survive_with_credential_redaction(self):
        def fail_prediction(_):
            raise RuntimeError("prediction layer dimensions mismatch") from ValueError(
                "expected 4 values, received 3; Bearer fixture-worker-token"
            )

        inference = SimpleNamespace(device=self.inference.device, model=self.inference.model, predict=fail_prediction)
        with self.assertLogs("magnet_runner.worker", level="INFO") as logs:
            with self._session(inference) as (client, statuses, _):
                outcome, response = self._exchange(client, _request(smiles=_PRIVATE))
                self.assertIs(outcome, RunnerTerminalOutcome.EXECUTION_FAILED)
                for fact in ("G01", "reported", "prediction", "RuntimeError", "prediction layer dimensions mismatch", "caused by", "expected 4 values, received 3"):
                    self.assertIn(fact, response["diagnostic"])
            rendered = "\n".join(logs.output)
            self.assertIn("request_id=1 phase=prediction error_type=RuntimeError", rendered)
            self.assertIn("fail_prediction", rendered)
            self.assertIn("expected 4 values, received 3", rendered)
            self.assertIn("redacted", rendered)
            self.assertNotIn("fixture-worker-token", rendered + canonical_json_bytes(response).decode())
        self.assertEqual(statuses, [worker.EXECUTION_FAILURE_STATUS])

    def test_unexpected_diagnostic_controls_and_size_do_not_block_failure_frame(self):
        def fail_prediction(_):
            raise RuntimeError("tensor constraint failed\x1b[31m\x00\ud800" + "x" * 10000)
        inference = SimpleNamespace(device=self.inference.device, model=self.inference.model, predict=fail_prediction)
        with self.assertLogs("magnet_runner.worker", level="INFO") as logs:
            with self._session(inference) as (client, statuses, _):
                outcome, response = self._exchange(client, _request())
                self.assertIs(outcome, RunnerTerminalOutcome.EXECUTION_FAILED)
                self.assertIn("tensor constraint failed", response["diagnostic"])
                self.assertIn("truncated", response["diagnostic"])
                self.assertLessEqual(len(response["diagnostic"]), MAX_FAILURE_MESSAGE_CHARS)
            self.assertLessEqual(max(map(len, logs.output)), 10 * 1024)
            rendered = "\n".join(logs.output) + response["diagnostic"]
            for unsafe in ("\x1b", "\x00", "\ud800"):
                self.assertNotIn(unsafe, rendered)
            rendered.encode("utf-8", errors="strict")
        self.assertEqual(statuses, [worker.EXECUTION_FAILURE_STATUS])

    def test_session_exception_retains_explanation_chain_without_secret(self):
        def fail_session(*args, **kwargs):
            raise RuntimeError("frame decoding failed") from ValueError(
                "declared frame length exceeded limit; password=fixture-session-secret"
            )
        client, server = socket.socketpair()
        with client, server, patch.object(worker.socket, "socket", return_value=server), \
                patch.object(worker.argparse.ArgumentParser, "parse_args", return_value=SimpleNamespace(session_fd=server.fileno(), lease_fd=self.lease.fileno(), operation="a" * 32, device="cpu")), \
                patch.object(worker.logging, "basicConfig"), \
                patch.object(worker, "serve", side_effect=fail_session), \
                self.assertLogs("magnet_runner.worker", level="ERROR") as logs:
            self.assertEqual(worker.main(), 1)
        rendered = "\n".join(logs.output)
        self.assertIn("frame decoding failed", rendered)
        self.assertIn("declared frame length exceeded limit", rendered)
        self.assertIn("RuntimeError", rendered)
        self.assertNotIn("fixture-session-secret", rendered)

    def test_partial_failure_send_retains_primary_cause_without_another_frame(self):
        class PartialFailurePort:
            def __init__(self):
                self.calls, self.accepted, self.closed = [], b"", False
            def sendall(self, frame):
                self.calls.append(frame)
                if len(self.calls) == 1:
                    self.accepted += frame
                else:
                    self.accepted += frame[:5]
                    raise OSError("failure frame delivery interrupted; Bearer fixture-delivery-token")
            def __enter__(self):
                return self
            def __exit__(self, *_):
                self.closed = True
        def fail_prediction(_):
            raise RuntimeError("primary model allocation failed")
        port = PartialFailurePort()
        inference = SimpleNamespace(device=self.inference.device, model=self.inference.model, predict=fail_prediction)
        with patch.object(worker.socket, "socket", return_value=port), \
                patch.object(worker.argparse.ArgumentParser, "parse_args", return_value=SimpleNamespace(session_fd=123, lease_fd=self.lease.fileno(), operation="a" * 32, device="cpu")), \
                patch.object(worker.logging, "basicConfig"), \
                patch.object(worker, "_load_inference", return_value=inference), \
                patch.object(worker, "receive_document", return_value=_request()), \
                self.assertLogs("magnet_runner.worker", level="ERROR") as logs:
            self.assertEqual(worker.main(), 1)
        self.assertEqual(len(port.calls), 2)
        self.assertEqual(port.accepted, port.calls[0] + port.calls[1][:5])
        self.assertTrue(port.closed)
        self.assertIn("failure frame delivery interrupted", logs.output[-1])
        self.assertIn("primary model allocation failed", logs.output[-1])
        self.assertNotIn("fixture-delivery-token", "\n".join(logs.output))

    def test_partial_success_send_closes_without_a_second_terminal_frame(self):
        class PartialSocket:
            def __init__(self):
                self.calls, self.accepted, self.closed = [], b"", False

            def sendall(self, frame):
                self.calls.append(frame)
                if len(self.calls) == 1:
                    self.accepted += frame
                else:
                    self.accepted += frame[:5]
                    raise OSError("socket connection reset; Bearer fixture-wire-token")

            def __enter__(self):
                return self

            def __exit__(self, *_):
                self.closed = True

        connection = PartialSocket()
        with patch.object(worker.socket, "socket", return_value=connection), \
                patch.object(worker.argparse.ArgumentParser, "parse_args", return_value=SimpleNamespace(session_fd=123, lease_fd=self.lease.fileno(), operation="a" * 32, device="cpu")), \
                patch.object(worker.logging, "basicConfig"), \
                patch.object(worker, "_load_inference", return_value=self.inference), \
                patch.object(worker, "receive_document", return_value=_request()), \
                self.assertLogs("magnet_runner.worker", level="INFO") as logs:
            self.assertEqual(worker.main(), 1)
        self.assertEqual(len(connection.calls), 2)
        self.assertEqual(connection.accepted, connection.calls[0] + connection.calls[1][:5])
        self.assertTrue(connection.closed)
        self.assertIn("socket connection reset", "\n".join(logs.output))
        self.assertNotIn("fixture-wire-token", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
