from __future__ import annotations

import os
import socket
import struct
import tempfile
import threading
import time
import unittest

from magnet_provider.e01.runner_session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MAX_FRAME_BYTES,
    READY_SCHEMA_ID,
    RunnerRequestIndeterminate,
    RunnerSessionClosed,
    RunnerSessionError,
    exchange_generate_request,
    open_ready_runner_session,
    project_model_input,
    receive_document,
    send_document,
    validate_generate_request,
    validate_generate_response,
    validate_ready_document,
)


class RunnerSessionTests(unittest.TestCase):
    def test_model_input_projection_uses_plain_canonical_decimals(self) -> None:
        self.assertEqual(
            project_model_input([400.0, 1.1, 1e-10, 1e20]),
            ["400", "1.1", "0.0000000001", "100000000000000000000"],
        )

    def test_opens_one_private_ready_runner_session(self) -> None:
        boot_id = "0123456789abcdef0123456789abcdef"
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
                                {"boot_id": boot_id, "schema_id": READY_SCHEMA_ID},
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
                            send_document(connection, {"schema_id": READY_SCHEMA_ID})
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
        self.assertEqual(
            validate_ready_document(
                {
                    "boot_id": "0123456789abcdef0123456789abcdef",
                    "schema_id": READY_SCHEMA_ID,
                }
            ),
            "0123456789abcdef0123456789abcdef",
        )

    def test_rejects_invalid_readiness(self) -> None:
        invalid_values = (
            None,
            {"schema_id": READY_SCHEMA_ID},
            {
                "boot_id": "0123456789abcdef0123456789abcdef",
                "extra": 1,
                "schema_id": READY_SCHEMA_ID,
            },
            {
                "boot_id": "0123456789abcdef0123456789abcdef",
                "schema_id": "magnet.e01.runner.ready.other",
            },
            {"boot_id": "not-a-boot-id", "schema_id": READY_SCHEMA_ID},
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
                request=request,
            ),
            "succeeded",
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
                    validate_generate_response(response, request=request)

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
            validate_generate_response(response, request=request)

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
                    validate_generate_response(response, request=request)

    def test_validates_both_exact_failure_outcomes(self) -> None:
        request = _generate_request()
        for schema_id, outcome in (
            (GENERATE_REJECTED_SCHEMA_ID, "rejected"),
            (GENERATE_FAILED_SCHEMA_ID, "execution_failed"),
        ):
            with self.subTest(schema_id=schema_id):
                response = {
                    "request_id": request["request_id"],
                    "schema_id": schema_id,
                }
                self.assertEqual(
                    validate_generate_response(response, request=request),
                    outcome,
                )
                with self.assertRaisesRegex(
                    RunnerSessionError,
                    "invalid_generate_failure_shape",
                ):
                    validate_generate_response(
                        response | {"message": "private diagnostic"},
                        request=request,
                    )

    def test_exchanges_one_exact_correlated_generation(self) -> None:
        request = _generate_request()
        response = _generation_response(request)
        owner, runner = socket.socketpair()
        with owner, runner:
            send_document(runner, response)
            self.assertEqual(
                exchange_generate_request(owner, request),
                ("succeeded", response),
            )
            self.assertEqual(receive_document(runner), request)

    def test_rejects_request_json_before_write_and_preserves_session(self) -> None:
        request = _generate_request()
        invalid_request = request | {"model_input": {"invalid": object()}}
        owner, runner = socket.socketpair()
        with owner, runner:
            with self.assertRaisesRegex(
                RunnerSessionError,
                "invalid_generate_request_json",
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
                ("succeeded", response),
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
                request=request,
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
                    validate_generate_response(value, request=request)  # type: ignore[arg-type]

    def test_round_trips_one_canonical_document(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            send_document(sender, {"request_id": 1, "schema_id": "example"})
            self.assertEqual(
                receive_document(receiver),
                {"request_id": 1, "schema_id": "example"},
            )

    def test_rejects_announced_oversize_before_body_read(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(struct.pack(">I", MAX_FRAME_BYTES + 1))
            with self.assertRaisesRegex(RunnerSessionError, "frame_too_large"):
                receive_document(receiver)

    def test_distinguishes_clean_close_from_truncated_frame(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.close()
            with self.assertRaises(RunnerSessionClosed):
                receive_document(receiver)

        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(struct.pack(">I", 3) + b"{")
            sender.close()
            with self.assertRaisesRegex(RunnerSessionError, "truncated_frame"):
                receive_document(receiver)

    def test_rejects_noncanonical_json(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            body = b'{"b":2, "a":1}'
            sender.sendall(struct.pack(">I", len(body)) + body)
            with self.assertRaisesRegex(RunnerSessionError, "invalid_canonical_json"):
                receive_document(receiver)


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
    return {
        "branch": "nmr",
        "candidates": [{"text": "C", "token_ids": [1], "tokens": ["C"]}],
        "decode": request["decode"],
        "model_input": request["model_input"],
        "request_id": request["request_id"],
        "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
        "seed": request["seed"],
    }


def _private_listener(socket_path: str) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(socket_path)
    os.chmod(socket_path, 0o600)
    listener.listen(1)
    listener.settimeout(1)
    return listener


if __name__ == "__main__":
    unittest.main()
