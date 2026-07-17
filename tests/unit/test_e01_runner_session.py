from __future__ import annotations

import os
import socket
import struct
import tempfile
import threading
import time
import unittest

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet_provider.canonical_json import JsonValue
from magnet_provider.e01.runner import E01Runner
from magnet_provider.e01.runner_session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    READY_SCHEMA_ID,
    exchange_generate_request,
    open_ready_runner_session,
    project_model_input,
    receive_document,
    send_document,
    validate_generate_request,
    validate_generate_response,
    validate_ready_document,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerSessionError,
    RunnerTerminalOutcome,
)


class E01RunnerWireTests(unittest.TestCase):
    def test_model_input_projection_uses_plain_canonical_decimals(self) -> None:
        self.assertEqual(
            project_model_input([400.0, 1.1, 1e-10, 1e20]),
            ["400", "1.1", "0.0000000001", "100000000000000000000"],
        )

    def test_opens_one_private_ready_runner_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            listener = _private_listener(socket_path)
            server_failures: list[BaseException] = []

            def serve_readiness() -> None:
                try:
                    with listener:
                        connection, _ = listener.accept()
                        with connection:
                            send_document(
                                connection,
                                {"schema_id": READY_SCHEMA_ID},
                            )
                except BaseException as error:
                    server_failures.append(error)

            server = threading.Thread(target=serve_readiness, daemon=True)
            server.start()
            try:
                connection = open_ready_runner_session(
                    socket_path,
                    startup_deadline=time.monotonic() + 2,
                )
                with connection:
                    self.assertIsNone(connection.gettimeout())
            finally:
                server.join(timeout=2)
            self.assertFalse(server.is_alive())
            self.assertEqual(server_failures, [])

    def test_ready_session_closes_invalid_peer_and_rejects_bad_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            listener = _private_listener(socket_path)
            observed_close: list[bytes] = []
            server_failures: list[BaseException] = []

            def serve_invalid_readiness() -> None:
                try:
                    with listener:
                        connection, _ = listener.accept()
                        with connection:
                            connection.settimeout(1)
                            send_document(connection, {})
                            observed_close.append(connection.recv(1))
                except BaseException as error:
                    server_failures.append(error)

            server = threading.Thread(target=serve_invalid_readiness, daemon=True)
            server.start()
            try:
                with self.assertRaisesRegex(RunnerSessionError, "invalid_ready_shape"):
                    open_ready_runner_session(
                        socket_path,
                        startup_deadline=time.monotonic() + 1,
                    )
            finally:
                server.join(timeout=2)
            self.assertFalse(server.is_alive())
            self.assertEqual(server_failures, [])
            self.assertEqual(observed_close, [b""])

        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "not-a-socket")
            os.mkdir(socket_path)
            with self.assertRaisesRegex(RuntimeError, "not a Unix socket"):
                open_ready_runner_session(
                    socket_path,
                    startup_deadline=time.monotonic() + 1,
                )

    def test_ready_session_uses_one_aggregate_startup_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            listener = _private_listener(socket_path)
            observed_close: list[bytes] = []

            def accept_without_readiness() -> None:
                with listener:
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(1)
                        observed_close.append(connection.recv(1))

            server = threading.Thread(target=accept_without_readiness, daemon=True)
            server.start()
            try:
                with self.assertRaisesRegex(TimeoutError, "timed out"):
                    open_ready_runner_session(
                        socket_path,
                        startup_deadline=time.monotonic() + 0.05,
                    )
            finally:
                server.join(timeout=2)
            self.assertFalse(server.is_alive())
            self.assertEqual(observed_close, [b""])

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(TimeoutError, "deadline expired"):
                open_ready_runner_session(
                    os.path.join(directory, "missing.sock"),
                    startup_deadline=time.monotonic(),
                )
            for invalid_deadline in (True, float("inf"), 10**1000):
                with self.subTest(invalid_deadline=invalid_deadline):
                    with self.assertRaisesRegex(ValueError, "must be finite"):
                        open_ready_runner_session(
                            os.path.join(directory, "missing.sock"),
                            startup_deadline=invalid_deadline,
                        )

    def test_validates_loaded_worker_readiness(self) -> None:
        self.assertIsNone(validate_ready_document({"schema_id": READY_SCHEMA_ID}))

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
                    validate_ready_document(value)  # type: ignore[arg-type]

    def test_validates_correlated_generation_and_execution_facts(self) -> None:
        request = _generate_request()
        self.assertEqual(
            validate_generate_response(
                _generation_response(request),
                request,
            ),
            RunnerTerminalOutcome.SUCCEEDED,
        )

    def test_rejects_invalid_generate_command_or_decode_policy(self) -> None:
        request = _generate_request()
        decode = request["decode"]
        assert type(decode) is dict
        invalid_requests = (
            request | {"request_id": True},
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

    def test_rejects_drifted_generation_execution_facts(self) -> None:
        request = _generate_request()
        drifted_values = {
            "request_id": 8,
            "seed": 43,
            "decode": request["decode"] | {"top_p": "0.5"},
            "model_input": {"other": "value"},
        }
        for field_name, drifted_value in drifted_values.items():
            with self.subTest(field_name=field_name):
                response = _generation_response(request)
                response[field_name] = drifted_value
                with self.assertRaisesRegex(
                    RunnerSessionError,
                    f"generate_{field_name}_mismatch",
                ):
                    validate_generate_response(response, request)

    def test_rejects_nested_boolean_alias_for_integer_model_input(self) -> None:
        request = _generate_request()
        response = _generation_response(request)
        response["model_input"] = {
            "atom_counts": {"C": True},
            "nmr": {"fixture": True},
        }

        with self.assertRaisesRegex(
            RunnerSessionError,
            "generate_model_input_mismatch",
        ):
            validate_generate_response(response, request)

    def test_rejects_invalid_generation_candidates(self) -> None:
        request = _generate_request()
        invalid_candidates = (
            [],
            [{"text": "C", "token_ids": [1, 2, 3], "tokens": ["C"]}],
            [{"text": "CN", "token_ids": [1], "tokens": ["C", "N"]}],
            [{"text": "N", "token_ids": [1], "tokens": ["C"]}],
            [{"extra": 1, "text": "C", "token_ids": [1], "tokens": ["C"]}],
        )
        for candidates in invalid_candidates:
            with self.subTest(candidates=candidates):
                response = _generation_response(request)
                response["candidates"] = candidates
                with self.assertRaises(RunnerSessionError):
                    validate_generate_response(response, request)

    def test_validates_both_exact_failure_outcomes(self) -> None:
        request = _generate_request()
        for schema_id, outcome in (
            (
                GENERATE_REJECTED_SCHEMA_ID,
                RunnerTerminalOutcome.REQUEST_REJECTED,
            ),
            (
                GENERATE_FAILED_SCHEMA_ID,
                RunnerTerminalOutcome.EXECUTION_FAILED,
            ),
        ):
            with self.subTest(schema_id=schema_id):
                response = {
                    "request_id": request["request_id"],
                    "schema_id": schema_id,
                }
                self.assertEqual(
                    validate_generate_response(response, request),
                    outcome,
                )
                with self.assertRaisesRegex(
                    RunnerSessionError,
                    "invalid_generate_failure_shape",
                ):
                    validate_generate_response(
                        response | {"message": "private diagnostic"},
                        request,
                    )

    def test_exchanges_one_exact_correlated_generation(self) -> None:
        request = _generate_request()
        response = _generation_response(request)
        owner, runner = socket.socketpair()
        with owner, runner:
            send_document(runner, response)
            self.assertEqual(
                exchange_generate_request(owner, request),
                (RunnerTerminalOutcome.SUCCEEDED, response),
            )
            self.assertEqual(receive_document(runner), request)

    def test_rejects_request_json_before_write_and_preserves_session(self) -> None:
        request = _generate_request()
        invalid_request = request | {"model_input": {"invalid": object()}}
        owner, runner = socket.socketpair()
        with owner, runner:
            with self.assertRaisesRegex(
                RunnerSessionError,
                "invalid_request_json",
            ):
                exchange_generate_request(owner, invalid_request)  # type: ignore[arg-type]

            runner.settimeout(0.01)
            with self.assertRaises(TimeoutError):
                runner.recv(1)
            runner.settimeout(None)

            response = _generation_response(request)
            send_document(runner, response)
            self.assertEqual(
                exchange_generate_request(owner, request),
                (RunnerTerminalOutcome.SUCCEEDED, response),
            )

    def test_closes_uncertain_or_drifted_exchange(self) -> None:
        request = _generate_request()

        owner, runner = socket.socketpair()
        runner.close()
        with owner:
            with self.assertRaises(RunnerRequestIndeterminate):
                exchange_generate_request(owner, request)
            self.assertEqual(owner.fileno(), -1)

        owner, runner = socket.socketpair()
        with owner, runner:
            runner.sendall(struct.pack(">I", 2) + b"{")
            runner.shutdown(socket.SHUT_WR)
            with self.assertRaises(RunnerRequestIndeterminate):
                exchange_generate_request(owner, request)
            self.assertEqual(owner.fileno(), -1)

        owner, runner = socket.socketpair()
        with owner, runner:
            send_document(
                runner,
                {
                    "request_id": 8,
                    "schema_id": GENERATE_REJECTED_SCHEMA_ID,
                },
            )
            with self.assertRaisesRegex(
                RunnerSessionError,
                "generate_request_id_mismatch",
            ):
                exchange_generate_request(owner, request)
            self.assertEqual(owner.fileno(), -1)

    def test_rejects_boolean_alias_for_failure_request_id(self) -> None:
        request = _generate_request() | {"request_id": 1}

        with self.assertRaisesRegex(
            RunnerSessionError,
            "generate_request_id_mismatch",
        ):
            validate_generate_response(
                {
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
                    validate_generate_response(value, request)  # type: ignore[arg-type]


class E01RunnerTests(unittest.IsolatedAsyncioTestCase):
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
                                "request_id": request["request_id"],
                                "schema_id": schema_id,
                            }
                        )
                        send_document(runner, response)
            except BaseException as error:
                runner_errors.append(error)

        runner_thread = threading.Thread(target=serve, daemon=True)
        runner_thread.start()
        e01_runner = E01Runner(owner, request_timeout=1)
        client_input = _client_input()
        try:
            with self.assertRaisesRegex(ValueError, "attempt-key contract"):
                await e01_runner.generate(
                    client_input=client_input,
                    provider_attempt_key="private value",
                )
            for expected_outcome in (
                RunnerTerminalOutcome.SUCCEEDED,
                RunnerTerminalOutcome.REQUEST_REJECTED,
                RunnerTerminalOutcome.EXECUTION_FAILED,
            ):
                outcome, _ = await e01_runner.generate(
                    client_input=client_input,
                    provider_attempt_key="e01-test-attempt",
                )
                self.assertIs(outcome, expected_outcome)

            self.assertEqual(
                [request["request_id"] for request in observed_requests],
                [1, 2, 3],
            )
            self.assertTrue(
                all(
                    request
                    == {
                        "decode": _analysis_decode(),
                        "model_input": {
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
                        "request_id": index,
                        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
                        "seed": 5_566_936_247_845_085_088,
                    }
                    for index, request in enumerate(observed_requests, start=1)
                )
            )
            self.assertEqual(owner.fileno(), -1)
            with self.assertRaisesRegex(RuntimeError, "retired"):
                await e01_runner.generate(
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
                    client_input=_client_input(),
                    provider_attempt_key="e01-test-attempt",
                )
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
        "model_input": {"atom_counts": {"C": 1}, "nmr": {"fixture": True}},
        "request_id": 7,
        "schema_id": GENERATE_REQUEST_SCHEMA_ID,
        "seed": 42,
    }


def _generation_response(request: dict[str, object]) -> dict[str, object]:
    decode = request["decode"]
    assert type(decode) is dict
    candidate_count = decode["num_return_sequences"]
    assert type(candidate_count) is int
    return {
        "branch": "nmr",
        "candidates": [
            {"text": "C", "token_ids": [1], "tokens": ["C"]}
            for _ in range(candidate_count)
        ],
        "decode": request["decode"],
        "model_input": request["model_input"],
        "request_id": request["request_id"],
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "seed": request["seed"],
    }


def _analysis_decode() -> dict[str, object]:
    return {
        "do_sample": True,
        "max_new_tokens": 96,
        "min_new_tokens": 1,
        "num_beams": 1,
        "num_return_sequences": 10,
        "temperature": "0.9",
        "top_k": None,
        "top_p": "0.95",
        "use_cache": True,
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


def _private_listener(socket_path: str) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_path)
    os.chmod(socket_path, 0o600)
    listener.listen(1)
    listener.settimeout(1)
    return listener


if __name__ == "__main__":
    unittest.main()
