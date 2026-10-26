from __future__ import annotations

import asyncio
import math
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.provider_pacing import (
    ProviderPacingError,
    call_provider_pace,
    paced_wait,
    require_provider_pace,
)


class ProviderPacingTests(unittest.IsolatedAsyncioTestCase):
    async def test_require_returns_exact_callable_without_invoking(self) -> None:
        pace = AsyncMock(return_value=False)
        self.assertIs(require_provider_pace(pace), pace)
        pace.assert_not_awaited()

    def test_require_rejects_missing_or_noncallable_port(self) -> None:
        for value in (None, object(), 1):
            with self.subTest(value=value), self.assertRaises(ProviderPacingError) as context:
                require_provider_pace(value)
            self.assertEqual(context.exception.reason, "invalid_result")

    async def test_call_passes_exact_inputs_and_retains_exact_boolean(self) -> None:
        interrupt = asyncio.Event()
        for result in (True, False):
            pace = AsyncMock(return_value=result)
            self.assertIs(
                await call_provider_pace(pace, interrupt, 1), result
            )
            pace.assert_awaited_once_with(interrupt, 1)

    async def test_call_rejects_invalid_result_without_truthiness(self) -> None:
        for result in (1, 0, None, "", object()):
            pace = AsyncMock(return_value=result)
            with self.subTest(result=result), self.assertRaises(ProviderPacingError) as context:
                await call_provider_pace(pace, None, 1)
            self.assertEqual(context.exception.reason, "invalid_result")

    async def test_call_propagates_callback_exception_and_cancellation(self) -> None:
        error = RuntimeError("callback")
        pace = AsyncMock(side_effect=error)
        with self.assertRaisesRegex(RuntimeError, "callback"):
            await call_provider_pace(pace, None, 1)

        cancelled = asyncio.CancelledError()
        pace = AsyncMock(side_effect=cancelled)
        with self.assertRaises(asyncio.CancelledError):
            await call_provider_pace(pace, None, 1)

    async def test_call_rejects_interrupt_and_interval_before_invocation(self) -> None:
        pace = AsyncMock(return_value=False)
        for interrupt in (object(), 1, "event"):
            with self.subTest(interrupt=interrupt), self.assertRaises(ProviderPacingError) as context:
                await call_provider_pace(pace, interrupt, 1)
            self.assertEqual(context.exception.reason, "invalid_interrupt")
        for interval in (True, 0, -1, math.inf, math.nan, "1", None, object()):
            with self.subTest(interval=interval), self.assertRaises(ProviderPacingError) as context:
                await call_provider_pace(pace, None, interval)
            self.assertEqual(context.exception.reason, "invalid_interval")
        pace.assert_not_awaited()

    async def test_paced_wait_preserves_jitter_and_delay_only_behavior(self) -> None:
        with patch("magnet_provider.provider_pacing.random.uniform", return_value=1.2) as uniform:
            with patch("magnet_provider.provider_pacing.asyncio.sleep", new=AsyncMock()) as sleep:
                self.assertFalse(await paced_wait(None, 1))
        uniform.assert_called_once_with(0.8, 1.2)
        sleep.assert_awaited_once_with(1.2)

    async def test_server_minimum_survives_the_lowest_jitter_and_is_stop_responsive(self) -> None:
        stop = asyncio.Event()
        with patch("magnet_provider.provider_pacing.random.uniform", side_effect=lambda low, _high: low) as uniform:
            wait = asyncio.create_task(call_provider_pace(paced_wait, stop, 60, minimum_delay_seconds=120))
            await asyncio.sleep(0)
            self.assertFalse(wait.done())
            stop.set()
            self.assertTrue(await asyncio.wait_for(wait, 0.5))
        self.assertGreaterEqual(uniform.call_args.args[0], 120)

    async def test_paced_wait_preserves_interrupt_and_cancellation(self) -> None:
        interrupt = asyncio.Event()
        interrupt.set()
        with patch("magnet_provider.provider_pacing.random.uniform", return_value=1):
            self.assertTrue(await paced_wait(interrupt, 1))

        async def cancelled_sleep(_delay: float) -> None:
            raise asyncio.CancelledError

        with patch("magnet_provider.provider_pacing.random.uniform", return_value=1):
            with patch("magnet_provider.provider_pacing.asyncio.sleep", new=cancelled_sleep):
                with self.assertRaises(asyncio.CancelledError):
                    await paced_wait(None, 1)
