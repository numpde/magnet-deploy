from __future__ import annotations

import socket
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from magnet.datasets_read.cat_vocab import CategoricalVocabulary
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    Client1HNmrCodec,
    ModelInputRejected,
)
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    READY_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    encode_model_input,
    receive_document,
)
from magnet_provider.runner_session import RunnerSessionClosed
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

    def to_model(self, _value: Client1HNmrInput) -> None:
        raise self.error


class ServingWorkerTests(unittest.TestCase):
    def test_execution_error_retains_exact_message_and_cause(self) -> None:
        failure = ValueError("exact model failure evidence")
        request, _, seed, decode = _parse_generate_command(_generate_request(1))
        inference = _inference()
        inference.resources.device = SimpleNamespace(type="cpu")
        inference.generate_from_nmr = lambda **_kwargs: (_ for _ in ()).throw(
            failure
        )

        with self.assertRaises(ServingExecutionError) as raised:
            _execute_generation(
                request_json=request,
                seed=seed,
                nmr_input=_client_input(),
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
                encode_model_input(_client_input()),
                atom_slots=80,
                inference=_inference(codec=_FailingCodec(failure)),
            )

        self.assertIs(raised.exception, failure)

    def test_oversized_model_diagnostic_is_not_repairable(self) -> None:
        diagnostic = "x" * 2_000
        with self.assertRaisesRegex(
            ServingExecutionError,
            "model input rejection raised ModelInputRejected",
        ) as raised:
            _accepted_model_input(
                encode_model_input(_client_input()),
                atom_slots=80,
                inference=_inference(
                    codec=_FailingCodec(ModelInputRejected(diagnostic))
                ),
            )

        self.assertEqual(
            str(raised.exception),
            f"model input rejection raised ModelInputRejected: {diagnostic}",
        )
        self.assertIsInstance(raised.exception.__cause__, ModelInputRejected)
        self.assertEqual(str(raised.exception.__cause__), diagnostic)

    def test_loaded_session_dispatches_validation_without_generation(self) -> None:
        request = _request(5, _client_input())
        sent: list[object] = []
        inference = _inference()
        inference.resources.cfg = SimpleNamespace(
            model=SimpleNamespace(
                atom_prototypes=SimpleNamespace(slot_count=80),
            ),
        )
        inference.resources.device = "cpu"

        with (
            patch(
                "runner.serving_worker.receive_document",
                side_effect=(request, RunnerSessionClosed()),
            ),
            patch(
                "runner.serving_worker.send_document",
                side_effect=lambda _, value: sent.append(value),
            ),
            patch(
                "runner.serving_worker._loaded_response_token_bounds",
                return_value=(1, 1),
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
                    "request_id": 5,
                    "schema_id": VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
                },
            ],
        )

    def test_generation_admission_rejection_keeps_the_session_running(self) -> None:
        sent: list[object] = []
        inference = _inference()
        inference.resources.cfg = SimpleNamespace(
            model=SimpleNamespace(
                atom_prototypes=SimpleNamespace(slot_count=80),
            ),
        )
        inference.resources.device = "cpu"
        diagnostic = "Cannot prepare model input: loaded admission changed."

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
        inference = _inference(
            codec=_FailingCodec(ModelInputRejected(source_diagnostic))
        )
        inference.resources.cfg = SimpleNamespace(
            model=SimpleNamespace(atom_prototypes=SimpleNamespace(slot_count=80))
        )
        inference.resources.device = "cpu"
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

    def test_validation_accepts_without_generation(self) -> None:
        client, worker = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(worker.close)

        _serve_model_input_validation(
            worker,
            request_json=_request(7, _client_input()),
            inference=_inference(),
            atom_slots=80,
        )

        self.assertEqual(
            receive_document(client),
            {
                "request_id": 7,
                "schema_id": VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
            },
        )

    def test_validation_rejection_retains_correction_evidence(self) -> None:
        client, worker = socket.socketpair()
        self.addCleanup(client.close)
        self.addCleanup(worker.close)
        inference = _inference()
        codec = inference.resources.client_nmr_codec
        rejected = Client1HNmrInput.from_json_dict(
            _client_input().as_json_dict()
            | {"nmr": _client_input().as_json_dict()["nmr"] | {"solvent": "other"}}
        )
        with self.assertRaises(ModelInputRejected) as raised:
            codec.to_model(rejected)
        diagnostic = str(raised.exception)

        _serve_model_input_validation(
            worker,
            request_json=_request(9, rejected),
            inference=inference,
            atom_slots=80,
        )

        self.assertEqual(
            receive_document(client),
            {
                "diagnostic": diagnostic,
                "request_id": 9,
                "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
            },
        )


def _inference(*, codec: object | None = None) -> SimpleNamespace:
    if codec is None:
        codec = Client1HNmrCodec(
            solvent_vocabulary=CategoricalVocabulary(("CDCl3", None)),
            multiplicity_vocabulary=CategoricalVocabulary(("d", None)),
            proton_nucleus_id=0,
        )
    return SimpleNamespace(resources=SimpleNamespace(client_nmr_codec=codec))


def _request(request_id: int, value: Client1HNmrInput) -> dict[str, object]:
    return {
        "model_input": encode_model_input(value),
        "request_id": request_id,
        "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    }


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
            "top_p": "1",
            "use_cache": True,
        },
        "model_input": encode_model_input(_client_input()),
        "request_id": request_id,
        "return_token_ids": False,
        "return_tokens": False,
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 1,
    }


def _client_input() -> Client1HNmrInput:
    return Client1HNmrInput.from_json_dict({
        "atom_counts": {"C": 2, "H": 6, "O": 1},
        "nmr": {
            "mhz": 400.0,
            "peaks": [{
                "integral": 3.0,
                "j_vals": [7.0],
                "multiplicity": "d",
                "shift_hi": 1.1,
                "shift_lo": 1.0,
            }],
            "solvent": "CDCl3",
        },
    })


if __name__ == "__main__":
    unittest.main()
