from __future__ import annotations

import socket
from types import SimpleNamespace
import unittest

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet.stairway.e_02_ch_nmrexp.inference import ModelInputRejected
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    decode_model_input,
    encode_model_input,
    receive_document,
)
from runner.serving_worker import (
    ModelInputRejectedByRunner,
    _accepted_model_input,
    _serve_model_input_validation,
)


class _FailingCodec:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def to_model(self, _value: ClientNmrInput) -> None:
        raise self.error


class _RecordingCodec:
    def __init__(self) -> None:
        self.values: list[ClientNmrInput] = []

    def to_model(self, value: ClientNmrInput) -> object:
        self.values.append(value)
        return object()


class ServingWorkerTests(unittest.TestCase):
    def test_expected_model_rejection_keeps_its_diagnostic(self) -> None:
        rejection = ModelInputRejected("source-backed correction")

        with self.assertRaises(ModelInputRejectedByRunner) as raised:
            _accepted_model_input(
                _model_input(),
                inference=SimpleNamespace(codec=_FailingCodec(rejection)),
            )

        self.assertEqual(str(raised.exception), str(rejection))

    def test_unexpected_converter_failure_propagates_unchanged(self) -> None:
        failure = ValueError("unexpected converter fault")

        with self.assertRaises(ValueError) as raised:
            _accepted_model_input(
                _model_input(),
                inference=SimpleNamespace(codec=_FailingCodec(failure)),
            )

        self.assertIs(raised.exception, failure)

    def test_model_diagnostic_retains_the_maximum_attempt_message(self) -> None:
        with self.assertRaises(ModelInputRejectedByRunner) as raised:
            _accepted_model_input(
                _model_input(),
                inference=SimpleNamespace(
                    codec=_FailingCodec(ModelInputRejected("x" * 2_000))
                ),
            )

        self.assertEqual(len(str(raised.exception)), MAX_FAILURE_MESSAGE_CHARS)
        self.assertTrue(str(raised.exception).endswith("…"))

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


if __name__ == "__main__":
    unittest.main()
