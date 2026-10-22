from __future__ import annotations

import asyncio
import errno
import os
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import magnet_provider.runner_session as runner_session

from magnet_provider.canonical_json import JsonValue
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerSession,
    RunnerSessionClosed,
    RunnerSessionError,
    RunnerTerminalOutcome,
    open_ready_runner_session,
    receive_runner_document,
    send_runner_document,
)


MAXIMUM_FRAME_BYTES = 64


class RunnerSessionMechanicsTests(unittest.TestCase):
    def test_interrupts_startup_readiness_without_waiting_for_its_deadline(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            socket_path = os.path.join(directory, "runner.sock")
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(socket_path)
            os.chmod(socket_path, 0o600)
            listener.listen(1)
            listener.settimeout(1)
            interrupt_read, interrupt_write = os.pipe2(
                os.O_CLOEXEC | os.O_NONBLOCK
            )
            failures: list[BaseException] = []

            def open_session() -> None:
                try:
                    open_ready_runner_session(
                        socket_path,
                        startup_deadline=time.monotonic() + 10,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                        validate_ready=lambda document: None,
                        interrupt_fd=interrupt_read,
                    )
                except BaseException as error:
                    failures.append(error)

            connector = threading.Thread(target=open_session, daemon=True)
            connector.start()
            connection, _ = listener.accept()
            try:
                connection.settimeout(1)
                os.write(interrupt_write, b"\0")
                connector.join(timeout=1)
                self.assertFalse(connector.is_alive())
                self.assertEqual(connection.recv(1), b"")
                self.assertEqual(len(failures), 1)
                self.assertIs(type(failures[0]), InterruptedError)
            finally:
                connection.close()
                listener.close()
                os.close(interrupt_read)
                os.close(interrupt_write)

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


class RunnerSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_lost_response_preserves_the_original_io_cause_privately(self) -> None:
        for cause in (
            RunnerSessionClosed("private socket closed"),
            runner_session._RunnerSessionTruncated("private partial frame"),
            OSError(errno.ECONNRESET, "private socket credential", "/private/socket/path"),
        ):
            with self.subTest(cause=type(cause).__name__):
                owner, peer = socket.socketpair()
                session = RunnerSession(
                    owner, maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    validate_response=_validate_echo, request_timeout=1,
                )
                try:
                    with patch.object(runner_session, "_receive_runner_document", side_effect=cause):
                        with self.assertRaises(RunnerRequestIndeterminate) as raised:
                            await session.exchange({"request_id": 1})
                    self.assertIs(raised.exception.__cause__, cause)
                    self.assertNotIn("private", str(raised.exception))
                    if isinstance(cause, OSError):
                        self.assertIn("ECONNRESET", str(raised.exception))
                        self.assertIn(os.strerror(errno.ECONNRESET), str(raised.exception))
                    self.assertEqual(owner.fileno(), -1)
                finally:
                    await session.aclose()
                    peer.close()

    async def test_idle_observation_rejects_only_known_bad_sessions(self) -> None:
        owner, runner = socket.socketpair()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=1,
        )
        try:
            self.assertFalse(session.is_retired)
            self.assertFalse(session.retire_if_idle_peer_closed())
            self.assertFalse(session.is_retired)
        finally:
            await session.aclose()
            runner.close()
        self.assertTrue(session.is_retired)

        owner, runner = socket.socketpair()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=1,
        )
        runner.close()
        self.assertTrue(session.retire_if_idle_peer_closed())
        self.assertTrue(session.is_retired)
        self.assertEqual(owner.fileno(), -1)
        await session.aclose()

        owner, runner = socket.socketpair()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=1,
        )
        try:
            runner.sendall(b"unexpected")
            with self.assertRaisesRegex(RunnerSessionError, "unexpected_idle_data"):
                session.retire_if_idle_peer_closed()
            self.assertTrue(session.is_retired)
            self.assertEqual(owner.fileno(), -1)
        finally:
            await session.aclose()
            runner.close()

    async def test_socket_close_error_cannot_bypass_active_join(self) -> None:
        owner, runner = socket.socketpair()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=1,
        )
        executor = session._executor
        connection = _CloseFailingConnection()
        session._connection = connection
        operation = asyncio.get_running_loop().create_future()
        session._active_request = operation
        try:
            closing = asyncio.create_task(session.aclose())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
            operation.set_exception(RuntimeError("test exchange failure"))
            await closing
            self.assertEqual(connection.close_calls, 1)
            with self.assertRaisesRegex(RuntimeError, "cannot schedule"):
                executor.submit(lambda: None)
        finally:
            owner.close()
            runner.close()

    async def test_non_terminal_validator_result_retires_the_session(self) -> None:
        owner, runner = socket.socketpair()
        failures: list[BaseException] = []

        def serve_response() -> None:
            try:
                with runner:
                    request = receive_runner_document(
                        runner,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
                    send_runner_document(
                        runner,
                        request,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
            except BaseException as error:
                failures.append(error)

        peer = threading.Thread(target=serve_response, daemon=True)
        peer.start()

        def invalid_validator(response: JsonValue, request: JsonValue) -> str:
            return "succeeded"

        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=invalid_validator,
            request_timeout=1,
        )
        try:
            with self.assertRaisesRegex(TypeError, "invalid outcome"):
                await session.exchange({"request_id": 1})
            self.assertEqual(owner.fileno(), -1)
        finally:
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())
        self.assertEqual(failures, [])

    async def test_prewrite_rejection_is_reusable_and_binds_sent_snapshot(
        self,
    ) -> None:
        owner, runner = socket.socketpair()
        received = threading.Event()
        release = threading.Event()
        failures: list[BaseException] = []

        def serve_valid_request() -> None:
            try:
                with runner:
                    request = receive_runner_document(
                        runner,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
                    received.set()
                    if not release.wait(timeout=1):
                        raise AssertionError("test peer was not released")
                    send_runner_document(
                        runner,
                        request,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
            except BaseException as error:
                failures.append(error)

        peer = threading.Thread(target=serve_valid_request, daemon=True)
        peer.start()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=1,
        )
        try:
            with self.assertRaisesRegex(RunnerSessionError, "invalid_request_json"):
                await session.exchange({"unsupported_float": 1.0})
            request: JsonValue = {"request_id": 1}
            operation = asyncio.create_task(session.exchange(request))
            self.assertTrue(await asyncio.to_thread(received.wait, 1))
            request["request_id"] = 2
            release.set()
            self.assertEqual(
                await operation,
                (RunnerTerminalOutcome.SUCCEEDED, {"request_id": 1}),
            )
        finally:
            release.set()
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())
        self.assertEqual(failures, [])

    async def test_worker_cancellation_does_not_invent_owner_cancellation(
        self,
    ) -> None:
        owner, runner = socket.socketpair()
        validator_entered = threading.Event()
        release_validator = threading.Event()

        def serve_response() -> None:
            with runner:
                request = receive_runner_document(
                    runner,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                )
                send_runner_document(
                    runner,
                    request,
                    maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                )

        def cancel_after_release(
            _response: JsonValue,
            _request: JsonValue,
        ) -> RunnerTerminalOutcome:
            validator_entered.set()
            if not release_validator.wait(timeout=1):
                raise AssertionError("test validator was not released")
            raise asyncio.CancelledError

        peer = threading.Thread(target=serve_response, daemon=True)
        peer.start()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=cancel_after_release,
            request_timeout=0.03,
        )
        operation = asyncio.create_task(session.exchange({"request_id": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(validator_entered.wait, 1))
            await asyncio.sleep(0.05)
            release_validator.set()
            with self.assertRaises(RunnerRequestIndeterminate):
                await operation
            self.assertEqual(operation.cancelling(), 0)
        finally:
            release_validator.set()
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())

    async def test_reuses_one_connection_and_restores_the_socket_timeout(self) -> None:
        owner, runner = socket.socketpair()
        failures: list[BaseException] = []

        def serve() -> None:
            try:
                with runner:
                    for _ in range(2):
                        request = receive_runner_document(
                            runner,
                            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                        )
                        send_runner_document(
                            runner,
                            request,
                            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                        )
            except BaseException as error:
                failures.append(error)

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=0.25,
        )
        try:
            for request_id in (1, 2):
                request: JsonValue = {"request_id": request_id}
                self.assertEqual(
                    await session.exchange(request),
                    (RunnerTerminalOutcome.SUCCEEDED, request),
                )
            self.assertIsNone(owner.gettimeout())
        finally:
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())
        self.assertEqual(failures, [])

    async def test_rejects_concurrent_exchange_instead_of_adding_a_queue(self) -> None:
        owner, runner = socket.socketpair()
        started = threading.Event()
        release = threading.Event()
        failures: list[BaseException] = []

        def serve() -> None:
            try:
                with runner:
                    request = receive_runner_document(
                        runner,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
                    started.set()
                    if not release.wait(timeout=1):
                        raise AssertionError("test peer was not released")
                    send_runner_document(
                        runner,
                        request,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
            except BaseException as error:
                failures.append(error)

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=1,
        )
        first = asyncio.create_task(session.exchange({"request_id": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            with self.assertRaisesRegex(RuntimeError, "already has an active request"):
                await session.exchange({"request_id": 2})
            release.set()
            await first
        finally:
            release.set()
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())
        self.assertEqual(failures, [])

    async def test_cancellation_retires_and_joins_the_blocking_exchange(self) -> None:
        owner, runner = socket.socketpair()
        started = threading.Event()
        release = threading.Event()
        validator_finished = threading.Event()
        failures: list[BaseException] = []

        def serve() -> None:
            try:
                with runner:
                    request = receive_runner_document(
                        runner,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
                    send_runner_document(
                        runner,
                        request,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
            except BaseException as error:
                failures.append(error)

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()

        def validate_after_release(
            response: JsonValue,
            request: JsonValue,
        ) -> RunnerTerminalOutcome:
            started.set()
            try:
                if not release.wait(timeout=1):
                    raise AssertionError("test validator was not released")
                return _validate_echo(response, request)
            finally:
                validator_finished.set()

        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=validate_after_release,
            request_timeout=1,
        )
        operation = asyncio.create_task(session.exchange({"request_id": 1}))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            operation.cancel()
            await asyncio.sleep(0)
            operation.cancel()
            await asyncio.sleep(0)
            self.assertFalse(operation.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await operation
            self.assertTrue(validator_finished.is_set())
            self.assertEqual(owner.fileno(), -1)
            with self.assertRaisesRegex(RuntimeError, "retired"):
                await session.exchange({"request_id": 2})
        finally:
            release.set()
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())
        self.assertEqual(failures, [])

    async def test_timeout_is_aggregate_and_joins_the_blocking_exchange(self) -> None:
        owner, runner = socket.socketpair()
        stopped = threading.Event()
        failures: list[BaseException] = []

        def trickle_response() -> None:
            try:
                with runner:
                    receive_runner_document(
                        runner,
                        maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
                    )
                    runner.sendall(struct.pack(">I", MAXIMUM_FRAME_BYTES))
                    while True:
                        runner.sendall(b"0")
                        time.sleep(0.005)
            except OSError:
                pass
            except BaseException as error:
                failures.append(error)
            finally:
                stopped.set()

        peer = threading.Thread(target=trickle_response, daemon=True)
        peer.start()
        session = RunnerSession(
            owner,
            maximum_frame_bytes=MAXIMUM_FRAME_BYTES,
            validate_response=_validate_echo,
            request_timeout=0.03,
        )
        try:
            with self.assertRaises(RunnerRequestIndeterminate) as raised:
                # This outer bound is a test safety net, not the mechanism under
                # test; the session must terminate on its shorter deadline.
                await asyncio.wait_for(
                    session.exchange({"request_id": 1}),
                    timeout=0.5,
                )
            self.assertIn("aggregate", str(raised.exception))
            self.assertIn("unconfirmed", str(raised.exception))
            self.assertIsNone(raised.exception.__cause__)
            self.assertEqual(owner.fileno(), -1)
        finally:
            await session.aclose()
            runner.close()
            peer.join(timeout=1)
        self.assertFalse(peer.is_alive())
        self.assertTrue(stopped.is_set())
        self.assertEqual(failures, [])


def _validate_echo(response: JsonValue, request: JsonValue) -> RunnerTerminalOutcome:
    if response != request:
        raise RunnerSessionError("response_mismatch")
    return RunnerTerminalOutcome.SUCCEEDED


class _CloseFailingConnection:
    def __init__(self) -> None:
        self.close_calls = 0

    def shutdown(self, _how: int) -> None:
        pass

    def close(self) -> None:
        self.close_calls += 1
        raise OSError("test socket close failure")


if __name__ == "__main__":
    unittest.main()
