from __future__ import annotations

import socket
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
                maximum_visible_token_bytes=1,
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

    def test_oversized_model_diagnostic_is_not_repairable(self) -> None:
        diagnostic = "x" * 2_000
        with self.assertRaisesRegex(
            ServingExecutionError,
            "model input rejection raised ModelInputRejected",
        ) as raised:
            _accepted_model_input(
                _model_input(),
                inference=SimpleNamespace(
                    codec=_FailingCodec(ModelInputRejected(diagnostic))
                ),
            )

        self.assertEqual(
            str(raised.exception),
            f"model input rejection raised ModelInputRejected: {diagnostic}",
        )
        self.assertIsInstance(raised.exception.__cause__, ModelInputRejected)
        self.assertEqual(str(raised.exception.__cause__), diagnostic)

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
            device="cpu",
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
                "runner.serving_worker._loaded_response_token_bounds",
                return_value=(1, 1),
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
                {"schema_id": READY_SCHEMA_ID},
                {
                    "diagnostic": diagnostic,
                    "request_id": 6,
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
            ],
        )

    def test_execution_failure_marks_api_bound_truncation(self) -> None:
        sent: list[object] = []
        source_diagnostic = "x" * 2_000
        inference = SimpleNamespace(
            codec=_FailingCodec(ModelInputRejected(source_diagnostic)),
            device="cpu",
        )
        diagnostic = (
            "model input rejection raised ModelInputRejected: "
            + source_diagnostic
        )

        with (
            patch(
                "runner.serving_worker.receive_document",
                return_value=_generate_request(8),
            ),
            patch(
                "runner.serving_worker.send_document",
                side_effect=lambda _, value: sent.append(value),
            ),
            patch(
                "runner.serving_worker._loaded_response_token_bounds",
                return_value=(1, 1),
            ),
        ):
            status = _serve_loaded(object(), inference=inference, load_seconds=0.1)

        self.assertEqual(status, 70)
        self.assertEqual(
            sent[-1],
            {
                "diagnostic": diagnostic[: 1_024 - len("... [truncated]")]
                + "... [truncated]",
                "request_id": 8,
                "schema_id": GENERATE_FAILED_SCHEMA_ID,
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
            "num_beams": 1,
            "num_return_sequences": 1,
            "temperature": "1",
            "top_k": None,
            "top_p": None,
            "use_cache": True,
        },
        "model_input": _model_input(),
        "request_id": request_id,
        "return_token_ids": False,
        "return_tokens": False,
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 1,
    }


if __name__ == "__main__":
    unittest.main()
