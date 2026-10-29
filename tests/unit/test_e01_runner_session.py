from __future__ import annotations

from provider_core.result_verbosity import ResultVerbosity

import socket
import threading
import unittest

from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)
from magnet_provider.canonical_json import JsonValue
from magnet_provider.failure_message import MAX_FAILURE_MESSAGE_CHARS
from magnet_provider_bindings.e_01_jvae_nmrexp.runner import E01Runner
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MAX_CANDIDATES,
    MAX_REQUEST_ID,
    MODEL_INPUT_REJECTED_SCHEMA_ID,
    READY_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
    VALIDATE_MODEL_INPUT_RESPONSE_SCHEMA_ID,
    decode_model_input,
    encode_model_input,
    receive_document,
    send_document,
    validate_generate_request,
    validate_generate_response,
    validate_model_input_request,
    validate_model_input_response,
    validate_ready_document,
)
from magnet_provider.runner_session import (
    RunnerSessionError,
    RunnerTerminalOutcome,
)


class E01RunnerWireTests(unittest.TestCase):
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

    def test_model_input_validation_retains_exact_diagnostic(self) -> None:
        request = {
            "model_input": encode_model_input(_client_input()),
            "request_id": 4,
            "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
        }
        diagnostic = "Cannot prepare model input: solvent 'other' is unsupported."
        response = {
            "diagnostic": diagnostic,
            "request_id": 4,
            "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
        }

        self.assertIs(validate_model_input_request(request), request)
        self.assertIs(
            validate_model_input_response(response, request),
            RunnerTerminalOutcome.REQUEST_REJECTED,
        )
        accepted = {
            "request_id": 4,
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
                accepted | {"request_id": 5},
                request,
            )

    def test_model_input_validation_rejects_unpublishable_diagnostics(self) -> None:
        request = {
            "model_input": encode_model_input(_client_input()),
            "request_id": 4,
            "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
        }
        for diagnostic in (
            "",
            "unsafe\0diagnostic",
            "x" * (MAX_FAILURE_MESSAGE_CHARS + 1),
        ):
            with self.subTest(diagnostic=diagnostic):
                with self.assertRaisesRegex(
                    RunnerSessionError,
                    "invalid_model_input_rejection_diagnostic",
                ):
                    validate_model_input_response(
                        {
                            "diagnostic": diagnostic,
                            "request_id": 4,
                            "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                        },
                        request,
                    )

    def test_model_input_wire_round_trip_uses_the_typed_constructor(self) -> None:
        client_input = _client_input()
        encoded = encode_model_input(client_input)
        nmr = encoded["nmr"]
        assert type(nmr) is dict

        self.assertEqual(nmr["mhz"], "400")
        self.assertEqual(decode_model_input(encoded), client_input)

    def test_model_input_wire_rejects_smiles_and_non_typed_counts(self) -> None:
        with self.assertRaisesRegex(
            RunnerSessionError,
            "unsupported_model_input_smiles",
        ):
            encode_model_input(
                Client1HNmrInput.from_json_dict(
                    _client_input().as_json_dict() | {"smiles": "CCO"}
                )
            )

        invalid = _client_input().as_json_dict()
        invalid["atom_counts"]["C"] = True
        with self.assertRaises(ClientInputError) as rejected:
            Client1HNmrInput.from_json_dict(invalid)

        encoded = encode_model_input(_client_input())
        encoded["atom_counts"] = {"C": True}
        with self.assertRaises(ClientInputError) as raised:
            decode_model_input(encoded)
        expected = str(rejected.exception)
        self.assertEqual(str(raised.exception), expected)
        self.assertIsNone(raised.exception.__cause__)

    def test_validates_loaded_worker_readiness(self) -> None:
        self.assertIsNone(validate_ready_document({"schema_id": READY_SCHEMA_ID, "device": "cpu"}))

    def test_rejects_invalid_readiness(self) -> None:
        invalid_values = (
            None,
            {},
            {
                "extra": 1,
                "schema_id": READY_SCHEMA_ID,
            },
            {
                "schema_id": "magnet.e01.runner.ready.other",
            },
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(RunnerSessionError):
                    validate_ready_document(value)


    def test_rejects_invalid_generate_command_or_decode_policy(self) -> None:
        request = _generate_request()
        decode = request["decode"]
        assert type(decode) is dict
        invalid_requests = (
            request | {"request_id": True},
            request | {"maximum_result_bytes": 0},
            request | {"result_context": []},
            request | {"decode": decode | {"unknown": 1}},
            request | {"decode": decode | {"max_new_tokens": 257}},
            request | {"decode": decode | {"min_new_tokens": 3}},
            request
            | {
                "decode": decode
                | {"num_beams": 1, "num_return_sequences": 2}
            },
            request | {"decode": decode | {"top_p": "1.0"}},
            request
            | {"decode": decode | {"temperature": "0." + ("0" * 400) + "1"}},
        )
        for invalid_request in invalid_requests:
            with self.subTest(invalid_request=invalid_request):
                with self.assertRaises(RunnerSessionError):
                    validate_generate_request(invalid_request)

    def test_rejects_wrong_generation_correlation(self) -> None:
        request = _generate_request()
        response = _generation_response(request) | {"request_id": 8}
        with self.assertRaisesRegex(RunnerSessionError, "generate_request_id_mismatch"):
            validate_generate_response(response, request)

    def test_success_keeps_scientific_payload_opaque(self) -> None:
        request = _generate_request()
        response = _generation_response(request)
        self.assertIs(validate_generate_response(response, request), RunnerTerminalOutcome.SUCCEEDED)
        for value in (None, {}, ""):
            with self.subTest(value=value), self.assertRaises(RunnerSessionError):
                validate_generate_response(response | {"result_json": value}, request)


    def test_validates_both_exact_failure_outcomes(self) -> None:
        request = _generate_request()
        diagnostic = "runner terminal evidence"
        for schema_id, outcome, kind in (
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
                self.assertEqual(
                    validate_generate_response(response, request),
                    outcome,
                )
                with self.assertRaisesRegex(
                    RunnerSessionError,
                    "invalid_generate_failure_shape",
                ):
                    validate_generate_response(
                        response | {"extra": "unexpected"},
                        request,
                    )

    def test_failure_diagnostic_must_fit_the_attempt_message(self) -> None:
        request = _generate_request()
        diagnostic = "x" * (MAX_FAILURE_MESSAGE_CHARS + 1)

        with self.assertRaisesRegex(
            RunnerSessionError, "invalid_generate_failure_diagnostic"
        ):
            validate_generate_response(
                {
                    "diagnostic": diagnostic,
                    "request_id": request["request_id"],
                    "schema_id": GENERATE_FAILED_SCHEMA_ID,
                    "failure_kind": "other",
                },
                request,
            )

    def test_generation_accepts_model_input_rejection_response(self) -> None:
        request = _generate_request()
        diagnostic = "Cannot prepare model input: solvent 'other' is unsupported."

        self.assertIs(
            validate_generate_response(
                {
                    "diagnostic": diagnostic,
                    "request_id": request["request_id"],
                    "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                },
                request,
            ),
            RunnerTerminalOutcome.REQUEST_REJECTED,
        )

    def test_rejects_boolean_alias_for_failure_request_id(self) -> None:
        request = _generate_request() | {"request_id": 1}

        with self.assertRaisesRegex(
            RunnerSessionError,
            "generate_request_id_mismatch",
        ):
            validate_generate_response(
                {
                    "diagnostic": "runner terminal evidence",
                    "request_id": True,
                    "schema_id": GENERATE_REJECTED_SCHEMA_ID,
                },
                request,
            )

    def test_rejects_unknown_malformed_or_mismatched_terminal_response(self) -> None:
        request = _generate_request()
        invalid_values = (
            None,
            {"request_id": 7},
            {"request_id": 7, "schema_id": "magnet.e01.runner.unknown.v1"},
            {"request_id": 8, "schema_id": GENERATE_REJECTED_SCHEMA_ID},
        )
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(RunnerSessionError):
                    validate_generate_response(value, request)


class E01RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_input_validation_exchanges_the_typed_request(self) -> None:
        owner, runner = socket.socketpair()
        diagnostic = "Cannot prepare model input: solvent 'other' is unsupported."
        observed_requests: list[dict[str, JsonValue]] = []
        runner_errors: list[BaseException] = []

        def serve() -> None:
            try:
                with runner:
                    request = validate_model_input_request(
                        receive_document(runner)
                    )
                    observed_requests.append(request)
                    send_document(
                        runner,
                        {
                            "diagnostic": diagnostic,
                            "request_id": request["request_id"],
                            "schema_id": MODEL_INPUT_REJECTED_SCHEMA_ID,
                        },
                    )
            except BaseException as error:
                runner_errors.append(error)

        runner_thread = threading.Thread(target=serve, daemon=True)
        runner_thread.start()
        client_input = _client_input()
        e01_runner = E01Runner(owner, request_timeout=1)
        try:
            outcome, response = await e01_runner.validate_model_input(
                client_input=client_input
            )
        finally:
            await e01_runner.aclose()
            runner_thread.join(timeout=1)
            runner.close()

        self.assertIs(outcome, RunnerTerminalOutcome.REQUEST_REJECTED)
        self.assertEqual(response["diagnostic"], diagnostic)
        self.assertEqual(
            observed_requests,
            [
                {
                    "model_input": encode_model_input(client_input),
                    "request_id": 1,
                    "schema_id": VALIDATE_MODEL_INPUT_REQUEST_SCHEMA_ID,
                }
            ],
        )
        self.assertFalse(runner_thread.is_alive())
        self.assertEqual(runner_errors, [])

    async def test_request_id_exhaustion_ends_boot_reuse(self) -> None:
        owner, peer = socket.socketpair()
        e01_runner = E01Runner(owner, request_timeout=1)
        try:
            e01_runner._next_request_id = MAX_REQUEST_ID + 1
            self.assertFalse(e01_runner.is_reusable)
            with self.assertRaisesRegex(RuntimeError, "ids are exhausted"):
                await e01_runner.generate(
                    result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                    client_input=_client_input(),
                    provider_attempt_key="e01-test-attempt",
                )
        finally:
            await e01_runner.aclose()
            peer.close()

    async def test_projects_requests_and_retires_only_after_execution_failure(
        self,
    ) -> None:
        owner, runner = socket.socketpair()
        observed_requests: list[dict[str, JsonValue]] = []
        runner_errors: list[BaseException] = []

        def serve() -> None:
            try:
                with runner:
                    for schema_id in (
                        GENERATE_RESPONSE_SCHEMA_ID,
                        GENERATE_REJECTED_SCHEMA_ID,
                        GENERATE_FAILED_SCHEMA_ID,
                    ):
                        request = validate_generate_request(receive_document(runner))
                        observed_requests.append(request)
                        response = (
                            _generation_response(request)
                            if schema_id == GENERATE_RESPONSE_SCHEMA_ID
                            else {
                                "diagnostic": "runner terminal evidence",
                                "request_id": request["request_id"],
                                "schema_id": schema_id,
                            }
                        )
                        if schema_id == GENERATE_FAILED_SCHEMA_ID:
                            response["failure_kind"] = "other"
                        send_document(runner, response)
            except BaseException as error:
                runner_errors.append(error)

        runner_thread = threading.Thread(target=serve, daemon=True)
        runner_thread.start()
        e01_runner = E01Runner(owner, request_timeout=1)
        client_input = _client_input()
        try:
            self.assertTrue(e01_runner.is_reusable)
            for expected_outcome in (
                RunnerTerminalOutcome.SUCCEEDED,
                RunnerTerminalOutcome.REQUEST_REJECTED,
                RunnerTerminalOutcome.EXECUTION_FAILED,
            ):
                outcome, _ = await e01_runner.generate(
                    result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                    client_input=client_input,
                    provider_attempt_key="e01-test-attempt",
                )
                self.assertIs(outcome, expected_outcome)
                self.assertEqual(
                    e01_runner.is_reusable,
                    expected_outcome
                    is not RunnerTerminalOutcome.EXECUTION_FAILED,
                )

            self.assertEqual(
                [request["request_id"] for request in observed_requests],
                [1, 2, 3],
            )
            for index, request in enumerate(observed_requests, start=1):
                self.assertEqual(request["request_id"], index)
                self.assertEqual(request["schema_id"], GENERATE_REQUEST_SCHEMA_ID)
                self.assertEqual(request["seed"], 5_566_936_247_845_085_088)
                self.assertEqual(
                    request["model_input"],
                    {
                        "atom_counts": {"C": 2, "H": 6, "O": 1},
                        "nmr": {
                            "mhz": "400",
                            "peaks": [
                                {
                                    "integral": "3",
                                    "j_vals": ["7"],
                                    "multiplicity": "d",
                                    "shift_hi": "1.1",
                                    "shift_lo": "1",
                                }
                            ],
                            "solvent": "CDCl3",
                        },
                    },
                )
                decode = request["decode"]
                self.assertIs(type(decode), dict)
                self.assertEqual(
                    set(decode),
                    {
                        "do_sample",
                        "max_new_tokens",
                        "min_new_tokens",
                        "num_beams",
                        "num_return_sequences",
                        "temperature",
                        "top_k",
                        "top_p",
                        "use_cache",
                    },
                )
                self.assertGreaterEqual(decode["num_return_sequences"], 1)
                self.assertLessEqual(
                    decode["num_return_sequences"], MAX_CANDIDATES
                )
                self.assertGreater(float(decode["top_p"]), 0.0)
                self.assertLessEqual(float(decode["top_p"]), 1.0)
                self.assertGreater(float(decode["temperature"]), 0.0)
                self.assertGreaterEqual(decode["max_new_tokens"], 1)
                self.assertGreaterEqual(decode["min_new_tokens"], 1)
                self.assertLessEqual(
                    decode["min_new_tokens"], decode["max_new_tokens"]
                )
                self.assertGreaterEqual(decode["num_beams"], 1)
                self.assertIs(type(decode["do_sample"]), bool)
                self.assertIs(type(decode["use_cache"]), bool)
            self.assertTrue(
                all(request["decode"] == observed_requests[0]["decode"] for request in observed_requests)
            )
            self.assertFalse(e01_runner.is_reusable)
            self.assertEqual(owner.fileno(), -1)
            with self.assertRaisesRegex(RuntimeError, "retired"):
                await e01_runner.generate(
                    result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                    client_input=client_input,
                    provider_attempt_key="e01-test-attempt",
                )
        finally:
            await e01_runner.aclose()
            runner_thread.join(timeout=1)
            runner.close()
        self.assertFalse(runner_thread.is_alive())
        self.assertEqual(runner_errors, [])

    async def test_protocol_failure_retires_the_e01_boot(self) -> None:
        owner, runner = socket.socketpair()
        runner_errors: list[BaseException] = []

        def serve_drift() -> None:
            try:
                with runner:
                    receive_document(runner)
                    send_document(
                        runner,
                        {
                            "diagnostic": "runner terminal evidence",
                            "request_id": 99,
                            "schema_id": GENERATE_REJECTED_SCHEMA_ID,
                        },
                    )
            except BaseException as error:
                runner_errors.append(error)

        runner_thread = threading.Thread(target=serve_drift, daemon=True)
        runner_thread.start()
        e01_runner = E01Runner(owner, request_timeout=1)
        try:
            with self.assertRaisesRegex(
                RunnerSessionError,
                "generate_request_id_mismatch",
            ):
                await e01_runner.generate(
                    result_context={}, maximum_result_bytes=786432, verbosity=ResultVerbosity.MAX,
                    client_input=_client_input(),
                    provider_attempt_key="e01-test-attempt",
                )
            self.assertFalse(e01_runner.is_reusable)
            self.assertEqual(owner.fileno(), -1)
        finally:
            await e01_runner.aclose()
            runner_thread.join(timeout=1)
            runner.close()
        self.assertFalse(runner_thread.is_alive())
        self.assertEqual(runner_errors, [])


def _generate_request() -> dict[str, object]:
    return {
        "decode": {
            "do_sample": False, "max_new_tokens": 2, "min_new_tokens": 1,
            "num_beams": 1, "num_return_sequences": 1, "temperature": "1",
            "top_k": None, "top_p": "1", "use_cache": True,
        },
        "model_input": {"atom_counts": {"C": 1}, "nmr": {"fixture": True}},
        "request_id": 7, "result_context": {}, "maximum_result_bytes": 786432, "verbosity": "max",
        "schema_id": GENERATE_REQUEST_SCHEMA_ID, "seed": 42,
    }


def _generation_response(request: dict[str, object]) -> dict[str, object]:
    return {
        "request_id": request["request_id"], "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "result_json": '{"candidates":[{"future_field":1.25}]}',
    }


def _client_input() -> Client1HNmrInput:
    return Client1HNmrInput.from_json_dict(
        {
            "atom_counts": {"C": 2, "H": 6, "O": 1},
            "nmr": {
                "mhz": 400.0,
                "peaks": [
                    {
                        "integral": 3.0,
                        "j_vals": [7.0],
                        "multiplicity": "d",
                        "shift_hi": 1.1,
                        "shift_lo": 1.0,
                    }
                ],
                "solvent": "CDCl3",
            },
        }
    )


if __name__ == "__main__":
    unittest.main()
