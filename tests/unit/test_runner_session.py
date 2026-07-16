from __future__ import annotations

import asyncio
import socket
import struct
import threading
import unittest

from magnet_provider.canonical_json import JsonValue
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerSessionClosed,
    RunnerSessionClient,
    RunnerSessionError,
    RunnerTerminalOutcome,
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


class RunnerSessionClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_bounds_one_exchange_and_restores_the_socket_timeout(self) -> None:
        owner, runner = socket.socketpair()
        observed_timeouts: list[float | None] = []

        def exchange(
            connection: socket.socket,
            request: JsonValue,
        ) -> tuple[RunnerTerminalOutcome, JsonValue]:
            observed_timeouts.append(connection.gettimeout())
            return RunnerTerminalOutcome.SUCCEEDED, request

        client = RunnerSessionClient(
            owner,
            exchange=exchange,
            request_timeout=0.25,
        )
        try:
            self.assertEqual(
                await client.exchange({"request_id": 1}),
                (RunnerTerminalOutcome.SUCCEEDED, {"request_id": 1}),
            )
            self.assertEqual(observed_timeouts, [0.25])
            self.assertIsNone(owner.gettimeout())
        finally:
            await client.aclose()
            runner.close()

    async def test_rejects_concurrent_exchange_instead_of_adding_a_queue(self) -> None:
        owner, runner = socket.socketpair()
        started = threading.Event()
        release = threading.Event()

        def exchange(
            connection: socket.socket,
            request: JsonValue,
        ) -> tuple[RunnerTerminalOutcome, JsonValue]:
            started.set()
            if not release.wait(timeout=1):
                raise AssertionError("test exchange was not released")
            return RunnerTerminalOutcome.SUCCEEDED, request

        client = RunnerSessionClient(
            owner,
            exchange=exchange,
            request_timeout=1,
        )
        first = asyncio.create_task(client.exchange({"request_id": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            with self.assertRaisesRegex(RuntimeError, "already has an active request"):
                await client.exchange({"request_id": 2})
            release.set()
            await first
        finally:
            release.set()
            await client.aclose()
            runner.close()

    async def test_cancellation_retires_and_joins_the_blocking_exchange(self) -> None:
        owner, runner = socket.socketpair()
        started = threading.Event()
        stopped = threading.Event()

        def exchange(
            connection: socket.socket,
            request: JsonValue,
        ) -> tuple[RunnerTerminalOutcome, JsonValue]:
            started.set()
            try:
                connection.recv(1)
            finally:
                stopped.set()
            return RunnerTerminalOutcome.SUCCEEDED, request

        client = RunnerSessionClient(
            owner,
            exchange=exchange,
            request_timeout=1,
        )
        operation = asyncio.create_task(client.exchange({"request_id": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            operation.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await operation
            self.assertTrue(stopped.is_set())
            self.assertEqual(owner.fileno(), -1)
            with self.assertRaisesRegex(RuntimeError, "retired"):
                await client.exchange({"request_id": 2})
        finally:
            await client.aclose()
            runner.close()

    async def test_timeout_is_aggregate_and_joins_the_blocking_exchange(self) -> None:
        owner, runner = socket.socketpair()
        stopped = threading.Event()

        def exchange(
            connection: socket.socket,
            request: JsonValue,
        ) -> tuple[RunnerTerminalOutcome, JsonValue]:
            try:
                # A steady trickle stays below the socket inactivity timeout.
                # Only the async owner's aggregate deadline can end this call.
                while connection.recv(1):
                    pass
            finally:
                stopped.set()
            return RunnerTerminalOutcome.SUCCEEDED, request

        def trickle() -> None:
            try:
                while not stopped.wait(0.005):
                    runner.sendall(b"x")
            except OSError:
                pass

        writer = threading.Thread(target=trickle, daemon=True)
        writer.start()
        client = RunnerSessionClient(
            owner,
            exchange=exchange,
            request_timeout=0.03,
        )
        try:
            with self.assertRaises(RunnerRequestIndeterminate):
                # This outer bound is a test safety net, not the mechanism under
                # test; the client must terminate on its much shorter deadline.
                await asyncio.wait_for(
                    client.exchange({"request_id": 1}),
                    timeout=0.5,
                )
            self.assertTrue(stopped.is_set())
            self.assertEqual(owner.fileno(), -1)
        finally:
            await client.aclose()
            runner.close()
            writer.join(timeout=1)
        self.assertFalse(writer.is_alive())


if __name__ == "__main__":
    unittest.main()
