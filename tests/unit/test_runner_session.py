from __future__ import annotations

import socket
import struct
import unittest

from magnet_provider.runner_session import (
    RunnerSessionClosed,
    RunnerSessionError,
    exchange_runner_request,
    receive_runner_document,
    send_runner_document,
)


MAXIMUM_FRAME_BYTES = 64


class RunnerSessionMechanicsTests(unittest.TestCase):
    def test_round_trips_one_canonical_document(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            send_runner_document(
                sender,
                {"request_id": 1},
                maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            )
            self.assertEqual(
                receive_runner_document(
                    receiver,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                ),
                {"request_id": 1},
            )

    def test_rejects_announced_oversize_before_body_read(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(struct.pack(">I", MAXIMUM_FRAME_BYTES + 1))
            with self.assertRaisesRegex(RunnerSessionError, "frame_too_large"):
                receive_runner_document(
                    receiver,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                )

    def test_distinguishes_clean_close_from_truncated_frame(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.close()
            with self.assertRaises(RunnerSessionClosed):
                receive_runner_document(
                    receiver,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                )

        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(struct.pack(">I", 3) + b"{")
            sender.close()
            with self.assertRaisesRegex(RunnerSessionError, "truncated_frame"):
                receive_runner_document(
                    receiver,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                )

    def test_rejects_noncanonical_json(self) -> None:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            body = b'{"b":2, "a":1}'
            sender.sendall(struct.pack(">I", len(body)) + body)
            with self.assertRaisesRegex(
                RunnerSessionError,
                "invalid_canonical_json",
            ):
                receive_runner_document(
                    receiver,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                )

    def test_rejects_non_terminal_validator_result_and_closes_session(self) -> None:
        owner, runner = socket.socketpair()
        with owner, runner:
            send_runner_document(
                runner,
                {"response": 1},
                maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            )

            def invalid_validator(response: object, request: object) -> str:
                return "succeeded"

            with self.assertRaisesRegex(TypeError, "invalid outcome"):
                exchange_runner_request(
                    owner,
                    {"request_id": 1},
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    validate_response=invalid_validator,  # type: ignore[arg-type]
                )
            self.assertEqual(owner.fileno(), -1)
            self.assertEqual(
                receive_runner_document(
                    runner,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                ),
                {"request_id": 1},
            )

    def test_rejects_invalid_validator_before_write(self) -> None:
        owner, runner = socket.socketpair()
        with owner, runner:
            with self.assertRaisesRegex(TypeError, "must be callable"):
                exchange_runner_request(
                    owner,
                    {"request_id": 1},
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    validate_response=None,  # type: ignore[arg-type]
                )
            self.assertNotEqual(owner.fileno(), -1)
            runner.settimeout(0.01)
            with self.assertRaises(TimeoutError):
                runner.recv(1)

    def test_preserves_validator_os_error_after_complete_response(self) -> None:
        owner, runner = socket.socketpair()
        with owner, runner:
            send_runner_document(
                runner,
                {"response": 1},
                maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            )

            def failed_validator(response: object, request: object) -> object:
                raise OSError("validator failed")

            with self.assertRaisesRegex(OSError, "validator failed"):
                exchange_runner_request(
                    owner,
                    {"request_id": 1},
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    validate_response=failed_validator,  # type: ignore[arg-type]
                )
            self.assertEqual(owner.fileno(), -1)


if __name__ == "__main__":
    unittest.main()
