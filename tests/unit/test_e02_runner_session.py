from __future__ import annotations

import unittest

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientInputError,
    ClientNmrInput,
)
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS
from magnet_provider.runner_session import RunnerSessionError, RunnerTerminalOutcome
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    READY_SCHEMA_ID,
    validate_ready_document,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    decode_model_input,
    encode_model_input,
    validate_generate_request,
    validate_generate_response,
    validate_model_input_request,
    validate_model_input_response,
)


class RunnerSessionTests(unittest.TestCase):
    def test_retry_readiness_requires_loaded_cpu(self):
        self.assertIsNone(validate_ready_document({"schema_id": READY_SCHEMA_ID, "device": "cpu"}, require_cpu=True))
        with self.assertRaises(RunnerSessionError):
            validate_ready_document({"schema_id": READY_SCHEMA_ID, "device": "cuda"}, require_cpu=True)
        self.assertIsNone(validate_ready_document({"schema_id": READY_SCHEMA_ID, "device": "cuda"}))
        for device in (None, "", "gpu", 1, ["cpu"]):
            with self.subTest(device=device), self.assertRaises(RunnerSessionError):
                validate_ready_document({"schema_id": READY_SCHEMA_ID, "device": device}, require_cpu=True)
        with self.assertRaises(RunnerSessionError):
            validate_ready_document({"schema_id": READY_SCHEMA_ID}, require_cpu=True)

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

        invalid = value.as_json_dict()
        invalid["atom_inventory"][0]["count"] = "2"
        with self.assertRaises(ClientInputError) as rejected:
            ClientNmrInput.from_json_dict(invalid)

        encoded = encode_model_input(value)

        self.assertEqual(encoded["nmr"]["1H"]["mhz"], "400")
        self.assertEqual(decode_model_input(encoded), value)

        encoded["atom_inventory"][0]["count"] = "2"
        with self.assertRaises(ClientInputError) as raised:
            decode_model_input(encoded)
        expected = str(rejected.exception)
        self.assertEqual(str(raised.exception), expected)
        self.assertIsNone(raised.exception.__cause__)

    def test_request_and_selected_response_fields_share_one_contract(self) -> None:
        request = _request()
        self.assertIs(validate_generate_request(request), request)
        response = {
            "request_id": request["request_id"],
            "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
            "result_json": '{"candidates":[{"future_score":-1.25}]}',
        }
        self.assertIs(
            validate_generate_response(response, request),
            RunnerTerminalOutcome.SUCCEEDED,
        )

    def test_model_input_rejection_retains_one_bounded_diagnostic(self) -> None:
        request = {
            "model_input": _request()["model_input"],
            "request_id": 7,
            "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
        }
        diagnostic = "Cannot prepare model input: solvent='unknown' has no mapping."
        response = {
            "diagnostic": diagnostic,
            "request_id": 7,
            "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
        }

        self.assertIs(validate_model_input_request(request), request)
        self.assertIs(
            validate_model_input_response(response, request),
            RunnerTerminalOutcome.REQUEST_REJECTED,
        )
        accepted = {
            "request_id": 7,
            "schema_id": VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
        }
        self.assertIs(
            validate_model_input_response(accepted, request),
            RunnerTerminalOutcome.SUCCEEDED,
        )
        with self.assertRaisesRegex(
            RunnerSessionError,
            "validate_model_input_request_id_mismatch",
        ):
            validate_model_input_response(
                accepted | {"request_id": 8},
                request,
            )

        for invalid in (
            "",
            "x" * (MAX_FAILURE_MESSAGE_CHARS + 1),
            "private\0value",
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(
                RunnerSessionError,
                "invalid_model_input_rejection_diagnostic",
            ):
                validate_model_input_response(
                    response | {"diagnostic": invalid},
                    request,
                )

    def test_generation_terminal_failures_retain_exact_diagnostics(self) -> None:
        request = _request()
        diagnostic = "runner terminal evidence"
        for schema_id, expected, kind in (
            (GENERATE_REJECTED_SCHEMA_ID, RunnerTerminalOutcome.REQUEST_REJECTED, None),
            (GENERATE_FAILED_SCHEMA_ID, RunnerTerminalOutcome.EXECUTION_FAILED, "other"),
            (GENERATE_FAILED_SCHEMA_ID, RunnerTerminalOutcome.EXECUTION_FAILED, "model_operation"),
        ):
            with self.subTest(schema_id=schema_id):
                response = {
                    "diagnostic": diagnostic,
                    "request_id": request["request_id"],
                    "schema_id": schema_id,
                }
                if kind is not None:
                    response["failure_kind"] = kind
                    for invalid in (None, "unexpected", []):
                        with self.assertRaises(RunnerSessionError):
                            validate_generate_response(response | {"failure_kind": invalid}, request)
                    with self.assertRaises(RunnerSessionError):
                        validate_generate_response({key: value for key, value in response.items() if key != "failure_kind"}, request)
                self.assertIs(validate_generate_response(response, request), expected)
                with self.assertRaisesRegex(
                    RunnerSessionError, "invalid_generate_failure_shape"
                ):
                    validate_generate_response(
                        response | {"extra": "unexpected"}, request
                    )
                with self.assertRaisesRegex(
                    RunnerSessionError, "invalid_generate_failure_diagnostic"
                ):
                    validate_generate_response(
                        response
                        | {
                            "diagnostic": "x"
                            * (MAX_FAILURE_MESSAGE_CHARS + 1)
                        },
                        request,
                    )

    def test_generation_accepts_model_input_rejection_response(self) -> None:
        request = _request()

        self.assertIs(
            validate_generate_response(
                {
                    "diagnostic": (
                        "Cannot prepare model input: solvent='unknown' has no mapping."
                    ),
                    "request_id": request["request_id"],
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
                request,
            ),
            RunnerTerminalOutcome.REQUEST_REJECTED,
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
            "min_new_tokens": 1,
            "num_beams": 1,
            "num_return_sequences": 1,
            "temperature": "1",
            "top_k": None,
            "top_p": None,
            "use_cache": True,
        },
        "model_input": encode_model_input(model_input),
        "request_id": 1,
        "result_context": {},
        "maximum_result_bytes": 786432, "verbosity": "max",
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 1,
    }


if __name__ == "__main__":
    unittest.main()
