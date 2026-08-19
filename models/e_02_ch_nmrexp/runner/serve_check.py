"""Prove one loaded E02 runner boot through its public session contract."""

from __future__ import annotations

from time import monotonic

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.runner_session import (
    RunnerTerminalOutcome,
    abandon_runner_socket,
    open_ready_runner_session,
)
from magnet_runner_contracts.runner_e_02_ch_nmrexp.identity import (
    RUNNER_SOCKET_PATH,
)
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    GENERATE_REQUEST_SCHEMA_ID,
    MAX_FRAME_BYTES,
    encode_model_input,
    receive_document,
    send_document,
    validate_generate_response,
    validate_ready_document,
)


def main() -> None:
    connection = open_ready_runner_session(
        RUNNER_SOCKET_PATH,
        startup_deadline=monotonic() + 60,
        maximum_frame_bytes=MAX_FRAME_BYTES,
        validate_ready=validate_ready_document,
    )
    request = {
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
        "model_input": encode_model_input(_model_input()),
        "request_id": 1,
        "return_token_ids": True,
        "return_tokens": True,
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 1,
    }
    try:
        send_document(connection, request)
        response = receive_document(connection)
        if validate_generate_response(response, request) is not RunnerTerminalOutcome.SUCCEEDED:
            raise AssertionError("E02 runner did not return a successful generation")
    finally:
        abandon_runner_socket(connection)
    print("E02 runner session composition OK", flush=True)


def _model_input() -> ClientNmrInput:
    return ClientNmrInput.from_json_dict(
        {
            "atom_inventory": [
                {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2},
                {"atomic_number": 8, "isotope": 0, "formal_charge": 0, "count": 1},
            ],
            "nmr": {
                "13C": {
                    "mhz": 100.0,
                    "peaks": [
                        {
                            "integral": 1.0,
                            "j_vals": [],
                            "multiplicity": "s",
                            "shift_hi": 50.0,
                            "shift_lo": 50.0,
                        }
                    ],
                    "solvent": "CDCl3",
                }
            },
        }
    )


if __name__ == "__main__":
    main()
