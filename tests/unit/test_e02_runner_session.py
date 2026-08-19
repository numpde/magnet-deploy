from __future__ import annotations

import unittest

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.runner_session import RunnerTerminalOutcome
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    decode_model_input,
    encode_model_input,
    validate_generate_request,
    validate_generate_response,
)


class E02RunnerSessionTests(unittest.TestCase):
    def test_model_input_round_trips_integer_nullable_and_both_nuclei(self) -> None:
        value = ClientNmrInput.from_json_dict(
            {
                "atom_inventory": [
                    {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2}
                ],
                "nmr": {
                    "1H": {
                        "mhz": 400,
                        "peaks": [
                            {
                                "integral": None,
                                "j_vals": [7, None],
                                "multiplicity": "d",
                                "shift_hi": 2,
                                "shift_lo": None,
                            }
                        ],
                        "solvent": "CDCl3",
                    },
                    "13C": {
                        "mhz": None,
                        "peaks": [
                            {
                                "integral": 1.0,
                                "j_vals": [],
                                "multiplicity": None,
                                "shift_hi": 50.25,
                                "shift_lo": 50,
                            }
                        ],
                        "solvent": None,
                    },
                },
            }
        )

        encoded = encode_model_input(value)

        self.assertEqual(encoded["nmr"]["1H"]["mhz"], "400")
        self.assertEqual(decode_model_input(encoded), value)

    def test_request_and_selected_response_fields_share_one_contract(self) -> None:
        request = _request()
        self.assertIs(validate_generate_request(request), request)
        response = {
            "candidates": [
                {"smiles": "CO", "token_ids": [3, 4], "tokens": ["C", "O"]}
            ],
            "decode": request["decode"],
            "model_input": request["model_input"],
            "request_id": request["request_id"],
            "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
            "seed": request["seed"],
        }
        self.assertIs(
            validate_generate_response(response, request),
            RunnerTerminalOutcome.SUCCEEDED,
        )


def _request() -> dict[str, object]:
    model_input = ClientNmrInput.from_json_dict(
        {
            "atom_inventory": [
                {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 1}
            ],
            "nmr": {
                "13C": {
                    "mhz": 100,
                    "peaks": [
                        {
                            "integral": 1,
                            "j_vals": [],
                            "multiplicity": "s",
                            "shift_hi": 50,
                            "shift_lo": 50,
                        }
                    ],
                    "solvent": "CDCl3",
                }
            },
        }
    )
    return {
        "decode": {
            "do_sample": False,
            "max_new_tokens": 16,
            "num_beams": 1,
            "num_return_sequences": 1,
            "temperature": "1",
            "top_k": None,
            "top_p": None,
            "use_cache": True,
        },
        "model_input": encode_model_input(model_input),
        "request_id": 1,
        "return_token_ids": True,
        "return_tokens": True,
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 1,
    }


if __name__ == "__main__":
    unittest.main()
