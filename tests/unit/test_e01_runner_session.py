from __future__ import annotations

import socket
import struct
import unittest

from magnet_provider.e01.runner_session import (
    MAX_FRAME_BYTES,
    RunnerSessionClosed,
    RunnerSessionError,
    receive_document,
    send_document,
)


class RunnerSessionTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
