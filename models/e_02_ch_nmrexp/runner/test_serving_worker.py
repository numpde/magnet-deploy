from __future__ import annotations

from types import SimpleNamespace
import unittest

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet.stairway.e_02_ch_nmrexp.inference import ModelInputRejected
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import encode_model_input
from runner.serving_worker import GenerationRejected, _accepted_model_input


class _FailingCodec:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def to_model(self, _value: ClientNmrInput) -> None:
        raise self.error


class ServingWorkerTests(unittest.TestCase):
    def test_expected_model_rejection_keeps_its_diagnostic(self) -> None:
        rejection = ModelInputRejected("source-backed correction")

        with self.assertRaises(GenerationRejected) as raised:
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
