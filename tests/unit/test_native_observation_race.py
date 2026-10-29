"""Keep original native observation outcomes distinct from waiter expiry."""

import asyncio
from concurrent.futures import Future
import socket
import unittest

from magnet_provider.runner_session import (
    RunnerRequestIndeterminate, RunnerSession, RunnerSessionClosed, RunnerTerminalOutcome,
)


class _FatalObservation(BaseException):
    pass


class _NativeSession:
    original_exit = None

    def __init__(self):
        self.interrupted = False

    def mark_interruption(self):
        self.interrupted = True


class _Control:
    setup = None

    def __init__(self, outcome, *, direct_fatal=True):
        self.session = _NativeSession()
        self.reader = None
        self.outcome = outcome
        self.direct_fatal = direct_fatal

    async def observe_retirement(self, *, wait_seconds):
        if isinstance(self.outcome, BaseException) and not isinstance(self.outcome, Exception) and self.direct_fatal:
            raise self.outcome
        # The original SDK reader can finish after its waiter expires but
        # before the caller examines it. Its original concurrent Future stores
        # either successful completion or the exact native exception.
        self.reader = Future()
        if self.outcome is None:
            self.reader.set_result(None)
        else:
            self.reader.set_exception(self.outcome)
        raise TimeoutError('authored waiter expiration')


class NativeObservationRaceTests(unittest.IsolatedAsyncioTestCase):
    async def _exchange_with_closed_peer(self, control):
        connection, peer = socket.socketpair()
        session = RunnerSession(
            connection, maximum_frame_bytes=4096, request_timeout=2,
            validate_response=lambda response, request: RunnerTerminalOutcome.SUCCEEDED,
            lifecycle=control,
        )
        self.addCleanup(peer.close)
        peer.shutdown(socket.SHUT_WR)
        return session

    async def test_completed_success_after_waiter_expiry_is_not_a_reader_failure(self):
        control = _Control(None)
        session = await self._exchange_with_closed_peer(control)
        try:
            with self.assertRaises(RunnerRequestIndeterminate) as raised:
                await session.exchange({'request': 1})
            self.assertIsInstance(raised.exception.__cause__, RunnerSessionClosed)
            self.assertTrue(session.is_retired)
            self.assertTrue(control.session.interrupted)
        finally:
            await session.aclose()

    async def test_completed_reader_failure_preserves_the_original_error(self):
        original = RuntimeError('authored original reader failure')
        control = _Control(original)
        session = await self._exchange_with_closed_peer(control)
        try:
            with self.assertRaises(RunnerRequestIndeterminate) as raised:
                await session.exchange({'request': 1})
            cause = raised.exception.__cause__
            self.assertIsInstance(cause, ExceptionGroup)
            self.assertIs(cause.exceptions[1], original)
            self.assertTrue(session.is_retired)
        finally:
            await session.aclose()

    async def test_fatal_observation_retires_stream_and_preserves_exception(self):
        original = _FatalObservation('authored fatal observation')
        control = _Control(original)
        session = await self._exchange_with_closed_peer(control)
        try:
            with self.assertRaises(_FatalObservation) as raised:
                await session.exchange({'request': 1})
            self.assertIs(raised.exception, original)
            self.assertTrue(session.is_retired)
            self.assertTrue(control.session.interrupted)
        finally:
            await session.aclose()

    async def test_fatal_reader_finishing_after_waiter_expiry_remains_visible(self):
        original = _FatalObservation('authored fatal reader outcome')
        control = _Control(original, direct_fatal=False)
        session = await self._exchange_with_closed_peer(control)
        try:
            with self.assertRaises(BaseException) as raised:
                await session.exchange({'request': 1})
            outcome = raised.exception
            if isinstance(outcome, BaseExceptionGroup):
                self.assertIn(original, outcome.exceptions)
                self.assertTrue(any(isinstance(error, RunnerSessionClosed) for error in outcome.exceptions))
            else:
                self.assertIs(outcome, original)
                self.assertIsInstance(outcome.__cause__, RunnerSessionClosed)
            self.assertTrue(session.is_retired)
        finally:
            await session.aclose()

    async def test_process_exit_observation_preserves_eof_and_retires_stream(self):
        for exception_type in (SystemExit, KeyboardInterrupt):
            for direct in (True, False):
                with self.subTest(exception=exception_type.__name__, direct=direct):
                    original = exception_type('authored native observation failure')
                    control = _Control(original, direct_fatal=direct)
                    session = await self._exchange_with_closed_peer(control)
                    try:
                        try:
                            await session.exchange({'request': 1})
                        except BaseException as outcome:
                            self.assertIsInstance(outcome, BaseExceptionGroup)
                            self.assertIn(original, outcome.exceptions)
                            self.assertTrue(any(isinstance(error, RunnerSessionClosed) for error in outcome.exceptions))
                        else:
                            self.fail('native observation failure did not propagate')
                        self.assertTrue(session.is_retired)
                        self.assertTrue(control.session.interrupted)
                    finally:
                        await session.aclose()
