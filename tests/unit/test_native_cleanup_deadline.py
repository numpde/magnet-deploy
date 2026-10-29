"""Retain independent native stop and cleanup failures at the owner boundary."""

from concurrent.futures import Future
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock

from magnet_provider.native_runner_boot_owner import _retire_lifecycle
from provider_core.runner_session import RunnerStartupStopped


def _causes(error):
    pending, found, seen = [error], [], set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        found.append(current)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
    return found


class _Control:
    def __init__(self, *, setup, reader, stop_failure, retirement=None):
        self.session = SimpleNamespace(
            retirement=retirement, control_connected=True, close=Mock(),
            role='fixture', operation='a' * 32,
        )
        self.setup = setup
        self.reader = reader
        self.stop_failure = stop_failure
        self.retirement_deadline = time.monotonic() - 1
        self.connect = AsyncMock()
        self.join_retirement = AsyncMock()

    def request_stop(self):
        raise self.stop_failure


class NativeCleanupDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_failure_without_deadline_retains_failure_and_ownership(self):
        setup = Future()
        stop = OSError(5, 'authored native stop failure before deadline')
        control = _Control(setup=setup, reader=None, stop_failure=None)
        control.retirement_deadline = None
        control.request_stop = Mock(side_effect=stop)
        with self.assertRaises(OSError) as raised:
            await _retire_lifecycle(control)
        self.assertIs(raised.exception, stop)
        self.assertFalse(setup.done())
        control.session.close.assert_not_called()
        control.connect.assert_not_awaited()

    async def _assert_both_failures(self, control, independent):
        with self.assertRaises(BaseException) as raised:
            await _retire_lifecycle(control)
        observed = _causes(raised.exception)
        self.assertIn(control.stop_failure, observed)
        self.assertIn(independent, observed)
        return observed

    async def test_pending_setup_deadline_retains_stop_failure(self):
        setup = Future()
        stop = OSError(5, 'authored native stop failure')
        control = _Control(setup=setup, reader=None, stop_failure=stop)
        with self.assertRaises(BaseException) as raised:
            await _retire_lifecycle(control)
        observed = _causes(raised.exception)
        self.assertIn(stop, observed)
        self.assertTrue(any(isinstance(error, TimeoutError) for error in observed))
        self.assertFalse(setup.cancelled())
        control.session.close.assert_not_called()
        control.connect.assert_not_awaited()

    async def test_pending_reader_deadline_retains_stop_failure(self):
        setup, reader = Future(), Future()
        setup.set_result(None)
        stop = OSError(5, 'authored native stop failure')
        control = _Control(setup=setup, reader=reader, stop_failure=stop)
        with self.assertRaises(BaseException) as raised:
            await _retire_lifecycle(control)
        observed = _causes(raised.exception)
        self.assertIn(stop, observed)
        self.assertTrue(any(isinstance(error, TimeoutError) for error in observed))
        self.assertFalse(reader.cancelled())
        control.session.close.assert_not_called()
        control.join_retirement.assert_not_awaited()

    async def test_unstarted_setup_close_retains_stop_failure(self):
        stop = OSError(5, 'authored native stop failure')
        control = _Control(setup=None, reader=None, stop_failure=stop)
        result = await _retire_lifecycle(control)
        self.assertIs(result, stop)
        control.session.close.assert_called_once_with()

    async def test_unstarted_setup_close_failure_retains_stop_failure(self):
        stop, close = OSError(5, 'authored native stop failure'), OSError(6, 'authored native close failure')
        control = _Control(setup=None, reader=None, stop_failure=stop)
        control.session.close.side_effect = close
        await self._assert_both_failures(control, close)
        control.session.close.assert_called_once_with()

    async def test_confirmed_retirement_close_failure_retains_stop_failure(self):
        setup, reader = Future(), Future()
        setup.set_result(None)
        reader.set_result(None)
        stop, close = OSError(5, 'authored native stop failure'), OSError(6, 'authored native close failure')
        control = _Control(setup=setup, reader=reader, stop_failure=stop,
                           retirement=SimpleNamespace(returncode=0, scratch_released=True))
        control.retirement_deadline = time.monotonic() + 1
        control.session.close.side_effect = close
        await self._assert_both_failures(control, close)
        control.connect.assert_awaited_once()
        control.join_retirement.assert_awaited_once()
        control.session.close.assert_called_once_with()

    async def test_proved_no_effect_close_retains_stop_failure(self):
        stopped = RunnerStartupStopped('authored no-connect result')
        setup = Future()
        setup.set_exception(stopped)
        stop = OSError(5, 'authored native stop failure')
        control = _Control(setup=setup, reader=None, stop_failure=stop)
        control.session.control_connected = False
        control.connect.side_effect = stopped
        result = await _retire_lifecycle(control)
        self.assertIs(result, stop)
        control.session.close.assert_called_once_with()
        control.join_retirement.assert_not_awaited()

    async def test_proved_no_effect_close_failure_retains_stop_failure(self):
        stopped = RunnerStartupStopped('authored no-connect result')
        setup = Future()
        setup.set_exception(stopped)
        stop, close = OSError(5, 'authored native stop failure'), OSError(6, 'authored native close failure')
        control = _Control(setup=setup, reader=None, stop_failure=stop)
        control.session.control_connected = False
        control.connect.side_effect = stopped
        control.session.close.side_effect = close
        await self._assert_both_failures(control, close)
        control.session.close.assert_called_once_with()
        control.join_retirement.assert_not_awaited()
