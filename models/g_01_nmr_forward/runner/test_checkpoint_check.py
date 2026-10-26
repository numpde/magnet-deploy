"""Exercise the diagnostic's observation and forwarding boundaries synthetically.

Tiny native CPU inference supplies actual results; checkpoint loading is mocked
and counted only to test ownership. Buffered-frame faults are injected before
transmission. The maintained runtime lane separately consumes the real release.
"""

from copy import deepcopy
from dataclasses import fields, make_dataclass, replace
from decimal import Decimal
import errno
import math
import os
import fcntl
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet.stairway.g_01_nmr_forward.predict import ForwardInference, ForwardResult
from magnet_provider.runner_session import RunnerSessionClosed
from magnet_runner_contracts.runner_g_01_nmr_forward import session
from runner import checkpoint_check as check
from runner import serving_worker as worker
from runner.test_serving_worker import _inference, _request


_PRIVATE = "private_native_or_frame_381729"


class _Port:
    """Record exact bytes; optionally fail after accepting a prefix."""

    def __init__(self, *, fail=False):
        self.frames = []
        self.fail = fail
        self.closed = False
        self.accepted = b""

    def sendall(self, frame):
        self.frames.append(frame)
        if self.fail:
            self.accepted += frame[:5]
            raise OSError(_PRIVATE)
        self.accepted += frame

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True


def _frame(document):
    """Prepare bytes with the existing encoder, not a parallel frame grammar."""

    port = _Port()
    session.send_document(port, document)
    return port.frames[0]


class CheckpointCheckTests(unittest.TestCase):
    def setUp(self):
        self.lease = tempfile.TemporaryFile()
        self.addCleanup(self.lease.close)
        fcntl.flock(self.lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.inference = _inference()
        self.value = ForwardInput("CO", "CDCl3", "CDCl3")
        self.result = self.inference.predict(self.value)
        self.request = _request()
        self.response = {
            "schema_id": session.PREDICT_RESPONSE_SCHEMA_ID, "request_id": 1,
            "result": worker._result_document(self.result),
        }

    def _ready(self):
        """Supply counted synthetic state; readiness travels through the real codec."""

        witness, port = check._CheckpointWitness(), _Port()
        witness.checkpoint_loads = 1
        proxy = check._WitnessSocket(port, witness)
        proxy.sendall(_frame({"schema_id": session.READY_SCHEMA_ID}))
        port.frames.clear()
        return witness, port, proxy

    def _active(self, *, result=None):
        witness, port, proxy = self._ready()
        witness.observe_request(self.request)
        witness.observe_prediction(self.value)
        witness.active.result = self.result if result is None else result
        return witness, port, proxy

    def test_all_native_fields_and_exact_original_bytes_are_forwarded_once(self):
        witness, port, proxy = self._active()
        frame = _frame(self.response)
        proxy.sendall(frame)
        self.assertEqual(len(port.frames), 1)
        self.assertIs(port.frames[0], frame)
        self.assertIsNone(witness.active)
        self.assertEqual({field.name for field in fields(self.result)}, check._RESULT_FIELDS)

    def test_each_wire_valid_field_drift_is_refused_before_send(self):
        changes = {
            "projected_atom_mapped_cxsmiles": _PRIVATE,
            "h_atom_indices": [value + 1 for value in self.response["result"]["h_atom_indices"]],
            "c_atom_indices": [value + 1 for value in self.response["result"]["c_atom_indices"]],
            "h_multiplicity": [_PRIVATE] * len(self.result.h_multiplicity),
        }
        for field in ("h_shifts_ppm", "c_shifts_ppm"):
            changes[field] = ["123"] * len(self.response["result"][field])
        for field in ("h_reported_j_candidates_hz", "h_reported_j_count_probabilities"):
            changes[field] = [["123"] * len(row) for row in self.response["result"][field]]
        self.assertEqual(set(changes), {field.name for field in fields(self.result)})
        for field, replacement in changes.items():
            with self.subTest(field=field):
                _, port, proxy = self._active()
                response = deepcopy(self.response)
                response["result"][field] = replacement
                session.validate_predict_response(response, self.request)
                with self.assertLogs("magnet_runner.checkpoint_check", level="ERROR") as logs, self.assertRaises(AssertionError) as caught:
                    proxy.sendall(_frame(response))
                self.assertEqual(port.frames, [])
                rendered = str(caught.exception) + "\n".join(logs.output)
                self.assertIn(field, rendered)
                self.assertIn("request_id=1", rendered)
                self.assertNotIn(_PRIVATE, rendered)

    def test_decimal_fidelity_preserves_extreme_finite_values_and_zero(self):
        values = (-0.0, math.nextafter(0.0, 1.0), sys.float_info.max, -sys.float_info.max)
        for value in values:
            native = replace(self.result,
                h_shifts_ppm=(value,) * len(self.result.h_shifts_ppm),
                c_shifts_ppm=(value,) * len(self.result.c_shifts_ppm),
                h_reported_j_candidates_hz=tuple((value,) * 8 for _ in self.result.h_shifts_ppm),
                h_reported_j_count_probabilities=tuple((value,) * 9 for _ in self.result.h_shifts_ppm),
            )
            with self.subTest(value=value):
                _, port, proxy = self._active(result=native)
                response = {**self.response, "result": worker._result_document(native)}
                proxy.sendall(_frame(response))
                self.assertEqual(len(port.frames), 1)
                self.assertEqual(Decimal(response["result"]["h_shifts_ppm"][0]), Decimal(str(value)))

    def test_native_types_and_new_fields_cannot_be_laundered(self):
        cases = [
            replace(self.result, h_atom_indices=tuple(True for _ in self.result.h_atom_indices)),
            replace(self.result, c_atom_indices=list(self.result.c_atom_indices)),
            replace(self.result, h_multiplicity=tuple(1 for _ in self.result.h_multiplicity)),
            replace(self.result, h_shifts_ppm=tuple("1" for _ in self.result.h_shifts_ppm)),
            replace(self.result, h_reported_j_candidates_hz=tuple(list(row) for row in self.result.h_reported_j_candidates_hz)),
        ]
        for native in cases:
            witness, _, _ = self._active(result=native)
            with self.assertRaises(AssertionError):
                witness._check_result(self.response["result"], native)
        future_type = make_dataclass("FutureResult", [(field.name, field.type) for field in fields(ForwardResult)] + [("new_private_field", float)])
        future = future_type(**{field.name: getattr(self.result, field.name) for field in fields(self.result)}, new_private_field=1.0)
        witness, _, _ = self._active(result=future)
        with patch.object(check, "ForwardResult", future_type), self.assertRaises(AssertionError) as caught:
            witness._check_result(self.response["result"], future)
        self.assertNotIn("new_private_field", str(caught.exception))

    def test_empty_truncated_trailing_and_concatenated_frames_never_forward(self):
        frame = _frame(self.response)
        for malformed in (b"", frame[:2], frame[:-1], frame + b"x", frame + frame):
            with self.subTest(length=len(malformed)):
                witness, port, proxy = self._active()
                with self.assertRaises(AssertionError):
                    proxy.sendall(malformed)
                self.assertEqual(port.frames, [])
                self.assertIsNotNone(witness.active)

    def test_extra_load_calls_input_and_stale_association_fail_for_all_outcomes(self):
        responses = [self.response, *[
            {"schema_id": schema, "request_id": 1, "diagnostic": _PRIVATE}
            for schema in (session.PREDICT_REJECTED_SCHEMA_ID, session.PREDICT_FAILED_SCHEMA_ID)
        ]]
        for response in responses:
            for fault in ("load", "calls", "input", "association"):
                with self.subTest(schema=response["schema_id"], fault=fault):
                    witness, port, proxy = self._active()
                    witness.active.result = None if response is not self.response else self.result
                    if fault == "load":
                        witness.checkpoint_loads += 1
                    elif fault == "calls":
                        witness.observe_prediction(self.value)
                    elif fault == "input":
                        witness.active.value = ForwardInput("CCO", "CDCl3", "CDCl3")
                    else:
                        witness.active.request["request_id"] = 2
                    with self.assertRaises(AssertionError):
                        proxy.sendall(_frame(response))
                    self.assertEqual(port.frames, [])

    def test_request_snapshot_is_detached_and_rejection_cannot_reuse_result(self):
        witness, port, proxy = self._ready()
        witness.observe_request(self.request)
        self.request["model_input"]["smiles"] = _PRIVATE
        self.assertEqual(witness.active.request["model_input"]["smiles"], "CO")
        witness.observe_prediction(self.value)
        witness.active.rejected = True
        rejected = {"schema_id": session.PREDICT_REJECTED_SCHEMA_ID, "request_id": 1, "diagnostic": _PRIVATE}
        proxy.sendall(_frame(rejected))
        witness.observe_request(_request())
        witness.observe_prediction(self.value)
        with self.assertRaises(AssertionError):
            proxy.sendall(_frame(self.response))
        self.assertEqual(len(port.frames), 1)

    def test_duplicate_or_uncounted_readiness_is_not_forwarded(self):
        for loads in (0, 2):
            witness, port = check._CheckpointWitness(), _Port()
            witness.checkpoint_loads = loads
            with self.subTest(loads=loads), self.assertRaises(AssertionError):
                check._WitnessSocket(port, witness).sendall(_frame({"schema_id": session.READY_SCHEMA_ID}))
            self.assertEqual(port.frames, [])
        _, port, proxy = self._ready()
        with self.assertRaises(AssertionError):
            proxy.sendall(_frame({"schema_id": session.READY_SCHEMA_ID}))
        self.assertEqual(port.frames, [])

    def test_unsolicited_native_calls_are_not_hidden_by_readiness_or_response(self):
        witness, port = check._CheckpointWitness(), _Port()
        witness.checkpoint_loads = 1
        witness.observe_prediction(self.value)
        with self.assertRaises(AssertionError):
            check._WitnessSocket(port, witness).sendall(_frame({"schema_id": session.READY_SCHEMA_ID}))
        self.assertEqual(port.frames, [])
        witness, port, proxy = self._active()
        proxy.sendall(_frame(self.response))
        witness.observe_prediction(self.value)
        witness.observe_request(_request())
        witness.observe_prediction(self.value)
        witness.active.result = self.result
        with self.assertRaises(AssertionError):
            proxy.sendall(_frame(self.response))
        self.assertEqual(len(port.frames), 1)

    def test_native_rejection_cannot_be_invented_or_reclassified(self):
        for schema, rejected in (
            (session.PREDICT_REJECTED_SCHEMA_ID, False),
            (session.PREDICT_RESPONSE_SCHEMA_ID, True),
            (session.PREDICT_FAILED_SCHEMA_ID, True),
        ):
            witness, port, proxy = self._active()
            witness.active.rejected = rejected
            response = self.response if schema == session.PREDICT_RESPONSE_SCHEMA_ID else {
                "schema_id": schema, "request_id": 1, "diagnostic": _PRIVATE,
            }
            with self.subTest(schema=schema), self.assertRaises(AssertionError):
                proxy.sendall(_frame(response))
            self.assertEqual(port.frames, [])

    def test_partial_transport_error_is_unchanged_and_keeps_observation(self):
        witness, port, proxy = self._active()
        port.fail = True
        port.accepted = b""
        frame = _frame(self.response)
        with proxy, self.assertRaises(OSError) as caught:
            proxy.sendall(frame)
        self.assertEqual(str(caught.exception), _PRIVATE)
        self.assertEqual(port.frames, [frame])
        self.assertEqual(port.accepted, frame[:5])
        self.assertIsNotNone(witness.active)
        self.assertTrue(port.closed)

    def _run_main(self, requests, *, empty_success=False):
        """Run the real inherited FD without a thread; only the loader is replaced.

        The few tiny responses fit the socket buffer. Real half-close supplies
        owner EOF. Check closure before fixture cleanup can conceal an omission.
        """

        client, server = socket.socketpair()
        client.settimeout(5)
        fd = server.detach()
        original_socket = socket.socket
        original_predict = ForwardInference.predict
        original_receive = worker.receive_document
        original_send = worker.send_document
        original_load = worker.torch.load
        original_module = worker.socket
        for request in requests:
            session.send_document(client, request)
        client.shutdown(socket.SHUT_WR)

        def load(*, device):
            worker.torch.load("synthetic_checkpoint_only")
            return self.inference

        def send(connection, document):
            if empty_success and document["schema_id"] == session.PREDICT_RESPONSE_SCHEMA_ID:
                connection.sendall(b"")
            else:
                original_send(connection, document)

        try:
            with patch.object(worker, "_load_inference", side_effect=load) as loader, \
                    patch.object(worker.torch, "load", return_value=None) as torch_load, \
                    patch.object(worker, "send_document", side_effect=send), \
                    patch.object(worker.argparse.ArgumentParser, "parse_args", return_value=SimpleNamespace(session_fd=fd, lease_fd=self.lease.fileno(), operation="a" * 32, device="cpu")), \
                    patch.object(worker.logging, "basicConfig"), \
                    self.assertLogs("magnet_runner", level="INFO") as logs:
                status = check.main()
                self.assertIs(socket.socket, original_socket)
                self.assertEqual(loader.call_count, 1)
                self.assertEqual(torch_load.call_count, 1)
                self.assertIs(worker.torch.load, torch_load)
            self.assertIs(worker.torch.load, original_load)
            self.assertIs(ForwardInference.predict, original_predict)
            self.assertIs(worker.receive_document, original_receive)
            self.assertIs(worker.socket, original_module)
            responses = []
            while True:
                try:
                    responses.append(session.receive_document(client))
                except RunnerSessionClosed:
                    break
            self.assertNotIn(_PRIVATE, "\n".join(logs.output))
            return status, responses, logs.output
        finally:
            client.close()
            # If the worker failed to close, constructing this socket succeeds
            # and closes only this exact fixture FD; the assertion exposes it.
            try:
                leaked = original_socket(fileno=fd)
            except OSError as error:
                self.assertEqual(error.errno, errno.EBADF)
            else:
                leaked.close()
                self.fail("Cannot prove G01 diagnostic closure: the worker left its inherited session FD open.")

    def test_original_native_calls_rejection_reuse_and_owner_eof_in_one_boot(self):
        status, responses, logs = self._run_main([_request(1), _request(2, h="unknown", c=None), _request(3)])
        self.assertEqual(status, 72)
        self.assertEqual([response["schema_id"] for response in responses], [
            session.READY_SCHEMA_ID, session.PREDICT_RESPONSE_SCHEMA_ID,
            session.PREDICT_REJECTED_SCHEMA_ID, session.PREDICT_RESPONSE_SCHEMA_ID,
        ])
        self.assertEqual(sum("event=native_frame_verified" in log for log in logs), 3)
        self.assertEqual(sum("event=checkpoint_witness_ready" in log for log in logs), 1)

    def test_empty_outbound_frame_is_status_one_not_owner_eof_or_second_failure(self):
        status, responses, logs = self._run_main([_request()], empty_success=True)
        self.assertEqual(status, 1)
        self.assertEqual(responses, [{"schema_id": session.READY_SCHEMA_ID}])
        self.assertTrue(any("Cannot forward G01 diagnostic output" in log for log in logs))
        self.assertFalse(any("event=native_frame_verified" in log for log in logs))


if __name__ == "__main__":
    unittest.main()
