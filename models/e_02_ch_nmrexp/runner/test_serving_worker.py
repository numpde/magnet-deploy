from __future__ import annotations

from provider_core.result_verbosity import ResultVerbosity

from dataclasses import dataclass
import json
import socket
import threading

from magnet.generation import GeneratedCandidate, ModelOperationFailed
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.generation_result import generation_result_json
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_RESPONSE_SCHEMA_ID, GENERATE_RESULT_TOO_LARGE_SCHEMA_ID, MAX_FRAME_BYTES,
    send_document,
)
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet.stairway.e_02_ch_nmrexp.inference import ModelInputRejected
from magnet_provider.runner_session import RunnerSessionClosed
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    READY_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    decode_model_input,
    encode_model_input,
    receive_document,
)
from runner.serving_worker import (
    ModelInputRejectedByRunner,
    ServingExecutionError,
    _accepted_model_input,
    _execute_generation,
    _parse_generate_command,
    _serve_loaded,
    _serve_model_input_validation,
)


class _FailingCodec:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.node_slots = 80

    def to_model(self, _value: ClientNmrInput) -> None:
        raise self.error


class _RecordingCodec:
    def __init__(self) -> None:
        self.values: list[ClientNmrInput] = []

    def to_model(self, value: ClientNmrInput) -> object:
        self.values.append(value)
        return object()


class ServingWorkerTests(unittest.TestCase):
    def test_export_preserves_real_candidate_eos_padding_capping_and_new_fields(self):
        @dataclass(frozen=True, slots=True)
        class EvolvedCandidate(GeneratedCandidate):
            future_score: float = 0.125

        candidates = (
            EvolvedCandidate((37, 2, 4, 4), ("C",), -1.25, 2, True),
            GeneratedCandidate((8, 8, 8, 8), ("N", "N", "N", "N"), -9.5, 4, False),
        )
        inference = SimpleNamespace(
            codec=SimpleNamespace(node_slots=80), device=SimpleNamespace(type="cpu"),
            generate=lambda **_kwargs: candidates,
        )
        calls = []
        def generate(**kwargs):
            calls.append(kwargs)
            return candidates
        inference.generate = generate
        model_input = object()
        request, _, seed, decode = _parse_generate_command(_generate_request(1))
        response = _execute_generation(
            request_json=request, seed=seed,
            nmr_input=model_input, decode_config=decode, inference=inference,
        )
        client, worker = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(worker.close)
        send_document(worker, response)
        exported = json.loads(receive_document(client)["result_json"])
        first, capped = exported["candidates"]
        self.assertEqual(first, {
            "token_ids": [37, 2, 4, 4], "tokens": ["C"], "smiles": "C",
            "log_probability": -1.25, "token_count": 2, "terminated": True,
            "future_score": 0.125,
        })
        self.assertEqual(capped["token_ids"], [8, 8, 8, 8])
        self.assertEqual(capped["log_probability"], -9.5)
        self.assertFalse(capped["terminated"])
        self.assertEqual(capped["token_count"], 4)

        for verbosity in (ResultVerbosity.LOW, ResultVerbosity.MEDIUM):
            request, _, seed, decode = _parse_generate_command({**_generate_request(1), "verbosity": verbosity.value})
            response = _execute_generation(request_json=request, seed=seed,
                nmr_input=model_input, decode_config=decode, inference=inference)
            send_document(worker, response)
            filtered = json.loads(receive_document(client)["result_json"])
            self.assertEqual(filtered["verbosity"], verbosity.value)
            self.assertEqual("model_input" in filtered, verbosity is ResultVerbosity.MEDIUM)
            self.assertEqual(len(filtered["candidates"]), len(exported["candidates"]))
            for actual, full in zip(filtered["candidates"], exported["candidates"], strict=True):
                keys = ("smiles", "log_probability", "token_count", "terminated")
                self.assertEqual(actual, {key: full[key] for key in keys})
        self.assertEqual(calls, [calls[0]] * 3)

    def test_actual_payload_and_escaped_frame_limits_leave_boot_reusable(self):
        for boundary in ("public", "frame"):
            with self.subTest(boundary=boundary):
                # UTF-8 and control-envelope escaping have different byte costs.
                candidates = (GeneratedCandidate((7,), ('"\\é' * 22000,), -1.25, 1, False),)
                inference = SimpleNamespace(
                    codec=SimpleNamespace(node_slots=80), device=SimpleNamespace(type="cpu"),
                    generate=lambda **_kwargs: candidates,
                )
                request = _generate_request(1)
                request["maximum_result_bytes"] = 1 if boundary == "public" else 786432
                small = _generate_request(2)
                if boundary == "frame":
                    payload = generation_result_json(candidates, context=request["result_context"],
                        model_input=request["model_input"], decode=request["decode"], seed=1,
                        maximum_bytes=786432, verbosity=ResultVerbosity.MAX)
                    self.assertLess(len(payload.encode("utf-8")), request["maximum_result_bytes"])
                    self.assertGreater(len(canonical_json_bytes({
                        "schema_id": GENERATE_RESPONSE_SCHEMA_ID, "request_id": 1,
                        "result_json": payload,
                    })), MAX_FRAME_BYTES)
                client, worker = socket.socketpair()
                client.settimeout(3)
                errors = []
                def serve():
                    try:
                        with worker:
                            _serve_loaded(worker, inference=inference, load_seconds=0.1)
                    except RunnerSessionClosed:
                        pass
                    except BaseException as error:
                        errors.append(error)
                with patch("runner.serving_worker._accepted_model_input", return_value=decode_model_input(_model_input())):
                    thread = threading.Thread(target=serve)
                    thread.start()
                    try:
                        self.assertEqual(receive_document(client), {"schema_id": READY_SCHEMA_ID, "device": "cpu"})
                        send_document(client, request)
                        self.assertEqual(receive_document(client), {
                            "schema_id": GENERATE_RESULT_TOO_LARGE_SCHEMA_ID, "request_id": 1,
                        })
                        candidates = (GeneratedCandidate((7,), ("C",), -0.5, 1, False),)
                        send_document(client, small)
                        self.assertEqual(receive_document(client)["schema_id"], GENERATE_RESPONSE_SCHEMA_ID)
                    finally:
                        client.close()
                        thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])

    def test_only_cpu_model_invocation_failure_gets_distinct_response(self):
        for device, location, expected in (
            ("cpu", "model", "model_operation"),
            ("cuda", "model", "other"),
            ("cpu", "other", "other"),
            ("cpu", "result", "other"),
        ):
            with self.subTest(device=device, location=location):
                sent = []
                failure = ModelOperationFailed("model invocation failed")
                def generate(**_kwargs):
                    if location == "other":
                        raise ValueError("non-model failure")
                    if location == "model":
                        raise failure
                    return object()
                inference = SimpleNamespace(codec=SimpleNamespace(node_slots=80), device=SimpleNamespace(type=device), generate=generate)
                with (
                    patch("runner.serving_worker.receive_document", return_value=_generate_request(19)),
                    patch("runner.serving_worker.send_document", side_effect=lambda _, value: sent.append(value)),
                    patch("runner.serving_worker._accepted_model_input", return_value=decode_model_input(_model_input())),
                    patch("runner.serving_worker.generation_result_json", side_effect=failure),
                ):
                    _serve_loaded(object(), inference=inference, load_seconds=0.1)
                self.assertEqual(sent[0], {"schema_id": READY_SCHEMA_ID, "device": device})
                self.assertEqual(sent[-1]["schema_id"], GENERATE_FAILED_SCHEMA_ID)
                self.assertEqual(sent[-1]["failure_kind"], expected)
                self.assertEqual(sent[-1]["request_id"], 19)

    def test_execution_error_retains_exact_message_and_cause(self) -> None:
        failure = ValueError("exact model failure evidence")
        request, _, seed, decode = _parse_generate_command(_generate_request(1))
        inference = SimpleNamespace(
            device=SimpleNamespace(type="cpu"),
            generate=lambda **_kwargs: (_ for _ in ()).throw(failure),
        )

        with self.assertRaises(ServingExecutionError) as raised:
            _execute_generation(
                request_json=request,
                seed=seed,
                nmr_input=decode_model_input(_model_input()),
                decode_config=decode,
                inference=inference,
            )

        self.assertEqual(
            str(raised.exception),
            "model execution raised ValueError: exact model failure evidence",
        )
        self.assertIs(raised.exception.__cause__, failure)

    def test_unexpected_converter_failure_propagates_unchanged(self) -> None:
        failure = ValueError("unexpected converter fault")

        with self.assertRaises(ValueError) as raised:
            _accepted_model_input(
                _model_input(),
                inference=SimpleNamespace(codec=_FailingCodec(failure)),
            )

        self.assertIs(raised.exception, failure)

    def test_validation_rejection_sends_the_exact_safe_diagnostic(self) -> None:
        diagnostic = "Cannot prepare model input: source-backed correction."
        client, worker = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(worker.close)

        _serve_model_input_validation(
            worker,
            request_json={
                "model_input": _model_input(),
                "request_id": 7,
                "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
            },
            inference=SimpleNamespace(
                codec=_FailingCodec(ModelInputRejected(diagnostic))
            ),
            request_started_at=0,
        )

        self.assertEqual(
            receive_document(client),
            {
                "diagnostic": diagnostic,
                "request_id": 7,
                "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
            },
        )

    def test_validation_accepts_without_starting_generation(self) -> None:
        client, worker = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(worker.close)
        codec = _RecordingCodec()
        inference = SimpleNamespace(
            codec=codec,
            generate=lambda **_kwargs: self.fail("generation was started"),
        )

        _serve_model_input_validation(
            worker,
            request_json={
                "model_input": _model_input(),
                "request_id": 11,
                "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
            },
            inference=inference,
            request_started_at=0,
        )

        self.assertEqual(
            receive_document(client),
            {
                "request_id": 11,
                "schema_id": VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
            },
        )
        self.assertEqual(codec.values, [decode_model_input(_model_input())])

    def test_generation_admission_rejection_keeps_the_session_running(self) -> None:
        sent: list[object] = []
        diagnostic = "Cannot prepare model input: loaded admission changed."
        inference = SimpleNamespace(
            codec=SimpleNamespace(node_slots=80),
            device=SimpleNamespace(type="cpu"),
        )

        with (
            patch(
                "runner.serving_worker.receive_document",
                side_effect=(_generate_request(6), RunnerSessionClosed()),
            ),
            patch(
                "runner.serving_worker.send_document",
                side_effect=lambda _, value: sent.append(value),
            ),
            patch(
                "runner.serving_worker._accepted_model_input",
                side_effect=ModelInputRejectedByRunner(diagnostic),
            ),
            patch("runner.serving_worker._execute_generation") as generate,
            self.assertRaises(RunnerSessionClosed),
        ):
            _serve_loaded(object(), inference=inference, load_seconds=0.1)

        generate.assert_not_called()
        self.assertEqual(
            sent,
            [
                {"schema_id": READY_SCHEMA_ID, "device": "cpu"},
                {
                    "diagnostic": diagnostic,
                    "request_id": 6,
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
            ],
        )

    def test_oversized_model_rejection_stays_reusable(self) -> None:
        sent: list[object] = []
        source_diagnostic = "x" * 2_000
        inference = SimpleNamespace(
            codec=_FailingCodec(ModelInputRejected(source_diagnostic)),
            device=SimpleNamespace(type="cpu"),
        )
        diagnostic = (
            source_diagnostic[: 1_024 - len("... [truncated]")]
            + "... [truncated]"
        )

        with (
            patch(
                "runner.serving_worker.receive_document",
                side_effect=(_generate_request(8), RunnerSessionClosed()),
            ),
            patch(
                "runner.serving_worker.send_document",
                side_effect=lambda _, value: sent.append(value),
            ),
            self.assertRaises(RunnerSessionClosed),
        ):
            _serve_loaded(object(), inference=inference, load_seconds=0.1)

        self.assertEqual(
            sent[-1],
            {
                "diagnostic": diagnostic,
                "request_id": 8,
                "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
            },
        )
        self.assertEqual(len(sent[-1]["diagnostic"]), 1_024)


def _model_input() -> dict[str, object]:
    return encode_model_input(ClientNmrInput.from_json_dict({
        "atom_inventory": [
            {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 1},
        ],
        "nmr": {
            "13C": {
                "mhz": 100,
                "peaks": [{
                    "integral": 1,
                    "j_vals": [],
                    "multiplicity": None,
                    "shift_hi": 50,
                    "shift_lo": 50,
                }],
                "solvent": None,
            },
        },
    }))


def _generate_request(request_id: int) -> dict[str, object]:
    return {
        "decode": {
            "do_sample": False,
            "max_new_tokens": 2,
            "min_new_tokens": 1,
            "num_beams": 1,
            "num_return_sequences": 1,
            "temperature": "1",
            "top_k": None,
            "top_p": None,
            "use_cache": True,
        },
        "model_input": _model_input(),
        "request_id": request_id,
        "result_context": {"schema_id": "public.test.v1", "provider_attempt_key": "worker-test", "interpretation": {}},
        "maximum_result_bytes": 786432, "verbosity": "max",
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 1,
    }


if __name__ == "__main__":
    unittest.main()
