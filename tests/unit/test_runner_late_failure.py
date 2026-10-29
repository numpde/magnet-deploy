"""Scientific cancellation joins real socket work without losing independent failure."""

import asyncio
import socket
import threading
import unittest
from unittest.mock import patch

import magnet_provider.runner_session as runner_session
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate, RunnerSession, RunnerTerminalOutcome,
    receive_runner_document, send_runner_document,
)


class RunnerLateFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_keeps_prior_cause_and_late_validator_failure(self):
        connection, peer_socket = socket.socketpair()
        entered, release = threading.Event(), threading.Event()
        original = asyncio.CancelledError('authored cancellation')
        previous = LookupError('authored prior cause')
        sentinel = ValueError('authored validator failure')
        peer_failures = []

        def serve():
            try:
                with peer_socket:
                    request = receive_runner_document(peer_socket, maximum_frame_bytes=128)
                    send_runner_document(peer_socket, request, maximum_frame_bytes=128)
            except BaseException as error:
                peer_failures.append(error)

        def validate(_response, _request):
            entered.set()
            if not release.wait(3):
                raise AssertionError('validator gate was not released')
            raise sentinel

        async def interrupted_wait(*_args, **_kwargs):
            if not await asyncio.to_thread(entered.wait, 2):
                raise AssertionError('validator was not reached')
            raise original from previous

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(connection, maximum_frame_bytes=128, validate_response=validate, request_timeout=5)
        with patch.object(runner_session.asyncio, 'wait', side_effect=interrupted_wait):
            operation = asyncio.create_task(session.exchange({'request_id': 1}))
            try:
                async with asyncio.timeout(2):
                    while not session.is_retired:
                        await asyncio.sleep(.01)
                self.assertFalse(operation.done())
                release.set()
                with self.assertRaises(asyncio.CancelledError) as caught:
                    await operation
                self.assertIs(caught.exception, original)
                self.assertIsInstance(original.__cause__, BaseExceptionGroup)
                self.assertTrue(any(error is previous for error in original.__cause__.exceptions))
                self.assertTrue(any(error is sentinel for error in original.__cause__.exceptions))
            finally:
                release.set()
                await asyncio.gather(operation, return_exceptions=True)
                await session.aclose()
                await asyncio.to_thread(peer.join, 2)
                peer_socket.close()
        self.assertFalse(peer.is_alive())
        self.assertEqual(peer_failures, [])

    async def test_aggregate_timeout_joins_and_retains_late_validator_failure(self):
        connection, peer_socket = socket.socketpair()
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        sentinel = ValueError('authored validator failure')
        peer_failures = []

        def serve():
            try:
                with peer_socket:
                    request = receive_runner_document(peer_socket, maximum_frame_bytes=128)
                    send_runner_document(peer_socket, request, maximum_frame_bytes=128)
            except BaseException as error:
                peer_failures.append(error)

        def validate(_response, _request):
            entered.set()
            try:
                if not release.wait(3):
                    raise AssertionError('validator gate was not released')
                raise sentinel
            finally:
                finished.set()

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(connection, maximum_frame_bytes=128, validate_response=validate, request_timeout=.1)
        operation = asyncio.create_task(session.exchange({'request_id': 1}))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            async with asyncio.timeout(2):
                while not session.is_retired:
                    await asyncio.sleep(.01)
            self.assertFalse(operation.done())
            release.set()
            with self.assertRaises(RunnerRequestIndeterminate) as caught:
                await asyncio.wait_for(operation, 2)
            self.assertIs(caught.exception.__cause__, sentinel)
            self.assertTrue(finished.is_set())
        finally:
            release.set()
            await asyncio.gather(operation, return_exceptions=True)
            await session.aclose()
            await asyncio.to_thread(peer.join, 2)
            peer_socket.close()
        self.assertFalse(peer.is_alive())
        self.assertEqual(peer_failures, [])

    async def test_validator_cancellation_is_not_caller_cancellation(self):
        sentinel = asyncio.CancelledError('authored validator cancellation')
        outcome = await self._completed_validation_failure(sentinel)
        self.assertIs(outcome, sentinel)
        self.assertIsNot(outcome.__cause__, outcome)
        self.assertIsNot(outcome.__context__, outcome)
        self.assertEqual(asyncio.current_task().cancelling(), 0)

    async def test_validator_implicit_context_is_preserved(self):
        previous = LookupError('authored earlier failure')
        sentinel = ValueError('authored validator failure')
        outcome = await self._completed_validation_failure(sentinel, previous=previous)
        self.assertIs(outcome, sentinel)
        self.assertIs(outcome.__context__, previous)

    async def _completed_validation_failure(self, sentinel, *, previous=None):
        connection, peer_socket = socket.socketpair()
        peer_failures = []

        def serve():
            try:
                with peer_socket:
                    request = receive_runner_document(peer_socket, maximum_frame_bytes=128)
                    send_runner_document(peer_socket, request, maximum_frame_bytes=128)
            except BaseException as error:
                peer_failures.append(error)

        def validate(_response, _request):
            if previous is None:
                raise sentinel
            try:
                raise previous
            except LookupError:
                raise sentinel

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(connection, maximum_frame_bytes=128, validate_response=validate, request_timeout=5)
        try:
            try:
                await session.exchange({'request_id': 1})
            except BaseException as error:
                outcome = error
            else:
                self.fail('validator failure was not reported')
        finally:
            await session.aclose()
            await asyncio.to_thread(peer.join, 2)
            peer_socket.close()
        self.assertFalse(peer.is_alive())
        self.assertEqual(peer_failures, [])
        return outcome

    async def test_completed_response_preserves_exact_validator_timeout(self):
        connection, peer_socket = socket.socketpair()
        sentinel = TimeoutError('authored validator timeout')
        sentinel.add_note('authored validator evidence')
        peer_failures = []

        def serve():
            try:
                with peer_socket:
                    request = receive_runner_document(peer_socket, maximum_frame_bytes=128)
                    send_runner_document(peer_socket, request, maximum_frame_bytes=128)
            except BaseException as error:
                peer_failures.append(error)

        def validate(_response, _request):
            raise sentinel

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(connection, maximum_frame_bytes=128, validate_response=validate, request_timeout=5)
        try:
            with self.assertRaises(TimeoutError) as caught:
                await session.exchange({'request_id': 1})
            self.assertIs(caught.exception, sentinel)
            self.assertEqual(caught.exception.__notes__, ['authored validator evidence'])
            self.assertTrue(session.is_retired)
        finally:
            await session.aclose()
            await asyncio.to_thread(peer.join, 2)
            peer_socket.close()
        self.assertFalse(peer.is_alive())
        self.assertEqual(peer_failures, [])

    async def test_cancel_retains_validator_failure_after_complete_response(self):
        await self._check_late_validator_failure(concurrent_close=False)

    async def test_concurrent_close_joins_late_failing_validator(self):
        await self._check_late_validator_failure(concurrent_close=True)

    async def _check_late_validator_failure(self, *, concurrent_close):
        connection, peer_socket = socket.socketpair()
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        sentinel = ValueError('authored validator failure')
        peer_failures = []

        def serve():
            try:
                with peer_socket:
                    request = receive_runner_document(peer_socket, maximum_frame_bytes=128)
                    send_runner_document(peer_socket, request, maximum_frame_bytes=128)
            except BaseException as error:
                peer_failures.append(error)

        def validate(_response, _request):
            entered.set()
            try:
                if not release.wait(3):
                    raise AssertionError('validator gate was not released')
                raise sentinel
            finally:
                finished.set()

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(connection, maximum_frame_bytes=128, validate_response=validate, request_timeout=5)
        operation = asyncio.create_task(session.exchange({'request_id': 1}))
        close_task = None
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            operation.cancel('authored cancellation')
            await asyncio.sleep(0)
            self.assertFalse(operation.done())
            self.assertTrue(session.is_retired)
            if concurrent_close:
                close_task = asyncio.create_task(session.aclose())
                await asyncio.sleep(0)
                self.assertFalse(close_task.done())
            release.set()
            try:
                await operation
            except BaseException as error:
                outcome = error
            else:
                self.fail('cancelled exchange returned')
            self.assertTrue(finished.is_set())
            if close_task is not None:
                await asyncio.wait_for(close_task, 2)
            def graph(error, seen=None):
                if seen is None:
                    seen = set()
                if error is None or id(error) in seen:
                    return []
                seen.add(id(error))
                found = [error]
                if isinstance(error, BaseExceptionGroup):
                    for member in error.exceptions:
                        found.extend(graph(member, seen))
                found.extend(graph(error.__cause__, seen))
                found.extend(graph(error.__context__, seen))
                return found
            evidence = graph(outcome)
            self.assertTrue(any(isinstance(error, asyncio.CancelledError)
                                and error.args == ('authored cancellation',) for error in evidence))
            self.assertTrue(any(error is sentinel for error in evidence), repr(outcome))
        finally:
            release.set()
            await asyncio.gather(operation, return_exceptions=True)
            if close_task is not None:
                await asyncio.gather(close_task, return_exceptions=True)
            await session.aclose()
            await asyncio.to_thread(peer.join, 2)
            peer_socket.close()
        self.assertFalse(peer.is_alive())
        self.assertEqual(peer_failures, [])

    async def test_cancelled_blocked_socket_read_remains_ordinary_cancellation(self):
        connection, peer_socket = socket.socketpair()
        request_received = threading.Event()
        peer_errors = []

        def serve():
            try:
                with peer_socket:
                    receive_runner_document(peer_socket, maximum_frame_bytes=128)
                    request_received.set()
                    peer_socket.recv(1)
            except BaseException as error:
                peer_errors.append(error)

        peer = threading.Thread(target=serve, daemon=True)
        peer.start()
        session = RunnerSession(connection, maximum_frame_bytes=128,
            validate_response=lambda *_: RunnerTerminalOutcome.SUCCEEDED, request_timeout=5)
        operation = asyncio.create_task(session.exchange({'request_id': 1}))
        try:
            self.assertTrue(await asyncio.to_thread(request_received.wait, 2))
            operation.cancel('authored cancellation')
            with self.assertRaises(asyncio.CancelledError) as caught:
                await asyncio.wait_for(operation, 2)
            self.assertEqual(caught.exception.args, ('authored cancellation',))
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(session.is_retired)
        finally:
            await asyncio.gather(operation, return_exceptions=True)
            await session.aclose()
            await asyncio.to_thread(peer.join, 2)
            peer_socket.close()
        self.assertFalse(peer.is_alive())
        self.assertEqual(peer_errors, [])
