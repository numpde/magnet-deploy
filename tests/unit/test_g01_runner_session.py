"""Prove installed G01 wire structure and exchange, not scientific inference."""

from copy import deepcopy
from decimal import Decimal
from importlib import metadata
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
import unittest

from magnet.stairway.g_01_nmr_forward import client_input
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_runner_contracts.runner_g_01_nmr_forward import session
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    MAX_FRAME_BYTES,
    MAX_REQUEST_ID,
    PREDICT_FAILED_SCHEMA_ID,
    PREDICT_REJECTED_SCHEMA_ID,
    PREDICT_REQUEST_SCHEMA_ID,
    PREDICT_RESPONSE_SCHEMA_ID,
    READY_SCHEMA_ID,
    decode_model_input,
    encode_model_input,
    receive_document,
    send_document,
    validate_predict_request,
    validate_predict_response,
    validate_ready_document,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS
from magnet_provider.runner_session import (
    RunnerSession,
    RunnerSessionError,
    RunnerTerminalOutcome,
)


class G01InputWireTests(unittest.TestCase):
    def test_installed_input_is_the_authoritative_leaf_only(self) -> None:
        distribution = metadata.distribution("magnet-runner-contract-g01")
        scientific_sources = {
            str(path)
            for path in distribution.files
            if str(path).startswith("magnet/") and path.suffix == ".py"
        }
        self.assertEqual(
            scientific_sources,
            {"magnet/stairway/g_01_nmr_forward/client_input.py"},
        )
        for module in (client_input, session):
            origin = Path(module.__file__).resolve()
            self.assertTrue(origin.is_relative_to(Path(sys.prefix).resolve()))

    def test_fresh_import_needs_no_heavy_runtime(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "-P", "-c", """
import sys
for name in ('torch', 'torch_geometric', 'rdkit', 'omegaconf', 'numpy', 'inclusive', 'provider_core'):
    sys.modules[name] = None
from magnet_provider.diagnostic_text import diagnostic_text, exception_diagnostic
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_runner_contracts.runner_g_01_nmr_forward.session import (
    decode_model_input, encode_model_input,
)
value = ForwardInput('CCO', 'CDCl3', None)
assert type(decode_model_input(encode_model_input(value))) is ForwardInput
assert decode_model_input(encode_model_input(value)) == value
"""],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_independent_heads_and_strings_round_trip_unchanged(self) -> None:
        for h_solvent, c_solvent in (("CDCl3", None), (None, "DMSO"), ("H", "C")):
            with self.subTest(h=h_solvent, c=c_solvent):
                value = ForwardInput("  [13CH3:81]CO  ", h_solvent, c_solvent)
                encoded = encode_model_input(value)
                self.assertEqual(set(encoded), {"smiles", "h_solvent", "c_solvent"})
                decoded = decode_model_input(encoded)
                self.assertIs(type(decoded), ForwardInput)
                self.assertEqual(decoded, value)
        # Transport does not claim chemistry or solvent-vocabulary admission.
        value = ForwardInput("", " \n未知", None)
        self.assertEqual(decode_model_input(encode_model_input(value)), value)

    def test_wrong_containers_are_type_errors_without_value_rendering(self) -> None:
        class Hostile:
            def __repr__(self):
                raise AssertionError("received values must not be rendered")

        for value in (None, True, [], "private-input-marker", Hostile()):
            with self.subTest(type=type(value).__name__):
                with self.assertRaises(TypeError) as caught:
                    decode_model_input(value)
                self.assertIn("decode G01 prediction input", str(caught.exception))
                self.assertIn("object", str(caught.exception))
                self.assertNotIn("private-input-marker", str(caught.exception))
                with self.assertRaises(TypeError) as caught:
                    encode_model_input(value)
                self.assertIn("ForwardInput", str(caught.exception))

    def test_missing_and_extra_fields_are_value_errors_without_key_disclosure(self) -> None:
        encoded = encode_model_input(ForwardInput("CCO", "CDCl3", None))
        for value in (
            {},
            {key: item for key, item in encoded.items() if key != "c_solvent"},
            encoded | {"private-input-marker": "private-input-marker"},
        ):
            with self.subTest(keys=len(value)), self.assertRaises(ValueError) as caught:
                decode_model_input(value)
            message = str(caught.exception)
            self.assertIn("decode G01 prediction input", message)
            for name in ("smiles", "h_solvent", "c_solvent"):
                self.assertIn(name, message)
            self.assertNotIn("private-input-marker", message)

    def test_field_rejections_preserve_constructor_class_and_safe_evidence(self) -> None:
        encoded = encode_model_input(ForwardInput("private-input-marker", "H", "C"))
        for name in ("smiles", "h_solvent", "c_solvent"):
            with self.subTest(name=name):
                value = encoded | {name: {"private-input-marker": "private-input-marker"}}
                with self.assertRaises(TypeError) as expected:
                    ForwardInput(**value)
                with self.assertRaises(TypeError) as actual:
                    decode_model_input(value)
                self.assertEqual(str(actual.exception), str(expected.exception))
                self.assertIn(name, str(actual.exception))
                self.assertIn("dict", str(actual.exception))
                self.assertNotIn("private-input-marker", str(actual.exception))

    def test_no_requested_head_preserves_constructor_value_error(self) -> None:
        with self.assertRaises(ValueError) as caught:
            decode_model_input({
                "smiles": "private-input-marker", "h_solvent": None, "c_solvent": None,
            })
        message = str(caught.exception)
        self.assertIn("neither hydrogen nor carbon", message)
        self.assertNotIn("private-input-marker", message)


class G01PredictionFrameTests(unittest.TestCase):
    def test_ready_and_request_shapes_are_exact(self) -> None:
        validate_ready_document({"schema_id": READY_SCHEMA_ID})
        for value in (
            None, {}, {"schema_id": "private-input-marker"},
            {"schema_id": READY_SCHEMA_ID, "extra": True},
        ):
            with self.subTest(value=value), self.assertRaises(RunnerSessionError):
                validate_ready_document(value)
        request = _request()
        self.assertEqual(validate_predict_request(request), request)
        for value in (
            [], {}, request | {"extra": True},
            request | {"schema_id": "private-input-marker"},
        ):
            with self.subTest(value=value), self.assertRaises(RunnerSessionError) as caught:
                validate_predict_request(value)
            self.assertNotIn("private-input-marker", str(caught.exception))
        with self.assertRaises(TypeError):
            validate_predict_request(request | {"model_input": {
                "smiles": False, "h_solvent": "H", "c_solvent": None,
            }})

    def test_request_ids_and_response_correlation_reject_bool_and_drift(self) -> None:
        request = _request()
        for request_id in (0, MAX_REQUEST_ID):
            self.assertEqual(
                validate_predict_request(request | {"request_id": request_id})["request_id"],
                request_id,
            )
        for request_id in (False, True, -1, MAX_REQUEST_ID + 1, "7", None):
            with self.subTest(request_id=request_id), self.assertRaises(RunnerSessionError):
                validate_predict_request(request | {"request_id": request_id})
        for request_id in (True, 8, "7", None):
            with self.subTest(request_id=request_id), self.assertRaises(RunnerSessionError):
                validate_predict_response(_success(request) | {"request_id": request_id}, request)
        request = _request(request_id=1)
        with self.assertRaises(RunnerSessionError):
            validate_predict_response(_success(request) | {"request_id": True}, request)

    def test_success_preserves_independent_heads_and_blank_label_semantics(self) -> None:
        for h, c in ((True, False), (False, True), (True, True)):
            with self.subTest(h=h, c=c):
                request = _request(h=h, c=c)
                response = _success(request)
                self.assertIs(
                    validate_predict_response(response, request), RunnerTerminalOutcome.SUCCEEDED,
                )
                if h:
                    response["result"]["h_multiplicity"][0] = ""
                    self.assertIs(
                        validate_predict_response(response, request), RunnerTerminalOutcome.SUCCEEDED,
                    )

    def test_missing_extra_and_wrong_container_fields_fail_locally(self) -> None:
        request = _request()
        response = _success(request)
        invalid = [None, [], {}, response | {"private-input-marker": "private-input-marker"}]
        invalid.extend(
            {key: item for key, item in response.items() if key != missing}
            for missing in response
        )
        result = response["result"]
        invalid.extend(
            response | {"result": value}
            for value in (None, [], {}, result | {"private-input-marker": True})
        )
        invalid.extend(
            response | {"result": {
                key: item for key, item in result.items() if key != missing
            }}
            for missing in result
        )
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(RunnerSessionError) as caught:
                validate_predict_response(value, request)
            self.assertNotIn("private-input-marker", str(caught.exception))

    def test_atom_indices_are_ordered_exact_integers_and_requested(self) -> None:
        request = _request()
        response = _success(request)
        for field in ("h_atom_indices", "c_atom_indices"):
            for indices in (None, (), [], [True], [-1], [1, 1], [2, 1], ["1"]):
                with (
                    self.subTest(field=field, indices=indices),
                    self.assertRaises(RunnerSessionError),
                ):
                    validate_predict_response(
                        response | {"result": response["result"] | {field: indices}}, request,
                    )
        for h, c, field in ((False, True, "h_atom_indices"), (True, False, "c_atom_indices")):
            request = _request(h=h, c=c)
            response = _success(request)
            with self.assertRaises(RunnerSessionError):
                validate_predict_response(
                    response | {"result": response["result"] | {field: [0]}}, request,
                )

    def test_every_result_collection_is_aligned_and_unrequested_heads_are_empty(self) -> None:
        for h, c in ((True, False), (False, True), (True, True)):
            request = _request(h=h, c=c)
            response = _success(request)
            for field in (
                "h_shifts_ppm", "h_reported_j_candidates_hz",
                "h_reported_j_count_probabilities", "h_multiplicity", "c_shifts_ppm",
            ):
                value = response["result"][field]
                for malformed in (None, tuple(value), value + ["0"]):
                    with self.subTest(h=h, c=c, field=field), self.assertRaises(RunnerSessionError):
                        validate_predict_response(
                            response | {"result": response["result"] | {field: malformed}}, request,
                        )
        response = _success(_request())
        for field, width in (
            ("h_reported_j_candidates_hz", 8), ("h_reported_j_count_probabilities", 9),
        ):
            for row in (None, ["0"] * (width - 1), ["0"] * (width + 1)):
                result = deepcopy(response["result"])
                result[field][0] = row
                with self.subTest(field=field, row=row), self.assertRaises(RunnerSessionError):
                    validate_predict_response(response | {"result": result}, _request())
        for field, value in (
            ("projected_atom_mapped_cxsmiles", ""),
            ("projected_atom_mapped_cxsmiles", False), ("h_multiplicity", [False] * 6),
        ):
            with self.subTest(field=field), self.assertRaises(RunnerSessionError):
                validate_predict_response(
                    response | {"result": response["result"] | {field: value}}, _request(),
                )

    def test_all_numeric_fields_require_canonical_decimal_text_without_recode(self) -> None:
        request = _request()
        response = _success(request)
        fields = (
            "h_shifts_ppm", "c_shifts_ppm",
            "h_reported_j_candidates_hz", "h_reported_j_count_probabilities",
        )
        for field in fields:
            for value in (
                0, True, 1.25, None, "", "-0", "+1", "01", "1.0", "0.10", "1e-3",
                " 1", "1\n", "NaN", "Infinity", "private-input-marker",
            ):
                result = deepcopy(response["result"])
                if field in fields[:2]:
                    result[field][0] = value
                else:
                    result[field][0][0] = value
                with (
                    self.subTest(field=field, type=type(value)),
                    self.assertRaises(RunnerSessionError) as caught,
                ):
                    validate_predict_response(response | {"result": result}, request)
                self.assertNotIn("private-input-marker", str(caught.exception))
        for value in ("0", "-1", "0.125", "1" + "0" * 400, "0." + "0" * 400 + "1"):
            result = deepcopy(response["result"])
            result["h_shifts_ppm"][0] = value
            self.assertIs(
                validate_predict_response(response | {"result": result}, request),
                RunnerTerminalOutcome.SUCCEEDED,
            )

    def test_terminal_diagnostics_use_shared_bounds_not_privacy_or_control_filtering(self) -> None:
        request = _request()
        for schema_id, outcome in (
            (PREDICT_REJECTED_SCHEMA_ID, RunnerTerminalOutcome.REQUEST_REJECTED),
            (PREDICT_FAILED_SCHEMA_ID, RunnerTerminalOutcome.EXECUTION_FAILED),
        ):
            response = {
                "schema_id": schema_id, "request_id": request["request_id"],
                "diagnostic": "owned terminal explanation\n\x1b",
            }
            self.assertIs(validate_predict_response(response, request), outcome)
            self.assertIs(
                validate_predict_response(
                    response | {"diagnostic": "x" * MAX_FAILURE_MESSAGE_CHARS}, request,
                ),
                outcome,
            )
            for value in (
                None, "", "x" * (MAX_FAILURE_MESSAGE_CHARS + 1),
                "private-input-marker\0", "\ud800",
            ):
                with (
                    self.subTest(schema_id=schema_id),
                    self.assertRaises(RunnerSessionError) as caught,
                ):
                    validate_predict_response(response | {"diagnostic": value}, request)
                self.assertNotIn("private-input-marker", str(caught.exception))
            for malformed in (
                response | {"request_id": True}, response | {"result": {}},
                {key: item for key, item in response.items() if key != "diagnostic"},
            ):
                with self.assertRaises(RunnerSessionError):
                    validate_predict_response(malformed, request)

    def test_g01_cap_carries_large_numeric_text_and_rejects_oversized_headers(self) -> None:
        request = _request(h=True, c=False)
        response = _success(request)
        result = response["result"]
        # Synthetic capacity proof only; these rows are not a scientific result.
        tiny = format(Decimal(str(float.fromhex("0x0.0000000000001p-1022"))), "f")
        result.update({
            "h_atom_indices": list(range(160)), "h_shifts_ppm": [tiny] * 160,
            "h_reported_j_candidates_hz": [[tiny] * 8 for _ in range(160)],
            "h_reported_j_count_probabilities": [[tiny] * 9 for _ in range(160)],
            "h_multiplicity": ["s"] * 160,
        })
        self.assertIs(validate_predict_response(response, request), RunnerTerminalOutcome.SUCCEEDED)
        self.assertGreater(len(canonical_json_bytes(response)), 262_144)
        self.assertLess(len(canonical_json_bytes(response)), MAX_FRAME_BYTES)
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.settimeout(5)
            receiver.settimeout(5)
            failures = []

            def send() -> None:
                try:
                    send_document(sender, response)
                except BaseException as error:
                    failures.append(error)

            sending = threading.Thread(target=send, daemon=True)
            sending.start()
            try:
                self.assertEqual(receive_document(receiver), response)
            finally:
                sending.join(timeout=5)
            self.assertFalse(sending.is_alive())
            self.assertEqual(failures, [])
        sender, receiver = socket.socketpair()
        with sender, receiver:
            receiver.settimeout(1)
            sender.sendall(struct.pack(">I", MAX_FRAME_BYTES + 1))
            with self.assertRaises(RunnerSessionError) as caught:
                receive_document(receiver)
            self.assertEqual(caught.exception.reason, "frame_too_large")


class G01ExchangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_session_can_exchange_success_rejection_then_success(self) -> None:
        owner, peer = socket.socketpair()
        failures = []

        def serve() -> None:
            try:
                with peer:
                    for schema_id in (
                        PREDICT_RESPONSE_SCHEMA_ID, PREDICT_REJECTED_SCHEMA_ID,
                        PREDICT_RESPONSE_SCHEMA_ID,
                    ):
                        request = validate_predict_request(receive_document(peer))
                        response = (
                            _success(request) if schema_id == PREDICT_RESPONSE_SCHEMA_ID else {
                                "schema_id": schema_id, "request_id": request["request_id"],
                                "diagnostic": (
                                    "Cannot predict: this loaded model rejects the requested solvent."
                                ),
                            }
                        )
                        send_document(peer, response)
            except BaseException as error:
                failures.append(error)

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        session = RunnerSession(
            owner, maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_response=validate_predict_response, request_timeout=5,
        )
        try:
            for request_id, expected in enumerate((
                RunnerTerminalOutcome.SUCCEEDED, RunnerTerminalOutcome.REQUEST_REJECTED,
                RunnerTerminalOutcome.SUCCEEDED,
            )):
                outcome, response = await session.exchange(_request(request_id=request_id))
                self.assertIs(outcome, expected)
                self.assertEqual(response["request_id"], request_id)
                self.assertFalse(session.is_retired)
        finally:
            await session.aclose()
            peer.close()
            worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])

    async def test_generic_session_does_not_decide_execution_failure_retirement(self) -> None:
        owner, peer = socket.socketpair()
        failures = []

        def serve() -> None:
            try:
                with peer:
                    request = receive_document(peer)
                    send_document(peer, {
                        "schema_id": PREDICT_FAILED_SCHEMA_ID, "request_id": request["request_id"],
                        "diagnostic": (
                            "Cannot produce a prediction: model execution or output handling failed."
                        ),
                    })
            except BaseException as error:
                failures.append(error)

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        session = RunnerSession(
            owner, maximum_frame_bytes=MAX_FRAME_BYTES,
            validate_response=validate_predict_response, request_timeout=5,
        )
        try:
            outcome, _ = await session.exchange(_request())
            self.assertIs(outcome, RunnerTerminalOutcome.EXECUTION_FAILED)
            self.assertFalse(session.is_retired)
        finally:
            await session.aclose()
            peer.close()
            worker.join(timeout=1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])

    async def test_complete_protocol_fault_retires_stream_and_renders_safe_reason(self) -> None:
        for fault in ("id", "extra"):
            owner, peer = socket.socketpair()
            failures = []

            def serve() -> None:
                try:
                    with peer:
                        request = receive_document(peer)
                        response = _success(request)
                        if fault == "id":
                            response["request_id"] += 1
                        else:
                            response["private-input-marker"] = "private-input-marker"
                        send_document(peer, response)
                except BaseException as error:
                    failures.append(error)

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            session = RunnerSession(
                owner, maximum_frame_bytes=MAX_FRAME_BYTES,
                validate_response=validate_predict_response, request_timeout=5,
            )
            try:
                with self.assertRaises(RunnerSessionError) as caught:
                    await session.exchange(_request())
                self.assertTrue(session.is_retired)
                self.assertEqual(owner.fileno(), -1)
                message = str(caught.exception)
                self.assertTrue(message.startswith("runner session failed:"))
                self.assertIn("Cannot accept G01 prediction response", message)
                self.assertNotIn("private-input-marker", message)
            finally:
                await session.aclose()
                peer.close()
                worker.join(timeout=1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])


def _request(*, h=True, c=True, request_id=7):
    """Build a typed synthetic request, without claiming loaded admission."""

    return {
        "schema_id": PREDICT_REQUEST_SCHEMA_ID, "request_id": request_id,
        "model_input": encode_model_input(ForwardInput(
            "CCO", "CDCl3" if h else None, "DMSO" if c else None,
        )),
    }


def _success(request):
    """Supply a structurally plausible fixture, not checkpoint-backed output."""

    h = request["model_input"]["h_solvent"] is not None
    c = request["model_input"]["c_solvent"] is not None
    return {
        "schema_id": PREDICT_RESPONSE_SCHEMA_ID, "request_id": request["request_id"],
        "result": {
            "projected_atom_mapped_cxsmiles": "[H:4][C:1]([H:5])([H:6])[C:2]([H:7])([H:8])[O:3][H:9]",
            "h_atom_indices": list(range(3, 9)) if h else [],
            "h_shifts_ppm": ["1.25"] * 6 if h else [],
            "h_reported_j_candidates_hz": (
                [[str(value) for value in range(8, 0, -1)] for _ in range(6)] if h else []
            ),
            "h_reported_j_count_probabilities": (
                [["0.1"] * 8 + ["0.2"] for _ in range(6)] if h else []
            ),
            "h_multiplicity": ["s"] * 6 if h else [],
            "c_atom_indices": [0, 1] if c else [],
            "c_shifts_ppm": ["15.125", "55.5"] if c else [],
        },
    }
