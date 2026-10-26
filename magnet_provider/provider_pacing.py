"""Validate and implement the provider process pacing port."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import math
import random
from typing import TypeAlias


ProviderPace: TypeAlias = Callable[
    [asyncio.Event | None, float], Awaitable[bool]
]
_JITTER_MINIMUM = 0.8
_JITTER_MAXIMUM = 1.2
_VALID_REASONS = frozenset(
    {"invalid_interrupt", "invalid_interval", "invalid_result"}
)


class ProviderPacingError(RuntimeError):
    def __init__(self, reason: str) -> None:
        if reason not in _VALID_REASONS:
            raise ValueError("provider pacing reason is invalid")
        self.reason = reason
        super().__init__(reason)


def require_provider_pace(value: object, /) -> ProviderPace:
    if not callable(value):
        raise ProviderPacingError("invalid_result")
    return value  # type: ignore[return-value]


def _require_interrupt(value: object, /) -> asyncio.Event | None:
    if value is not None and not isinstance(value, asyncio.Event):
        raise ProviderPacingError("invalid_interrupt")
    return value


def _require_interval(value: object, /) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise ProviderPacingError("invalid_interval")
    return value


async def call_provider_pace(
    pace: ProviderPace,
    interrupt: asyncio.Event | None,
    interval: float,
    /,
    *,
    minimum_delay_seconds: float | None = None,
) -> bool:
    """Pass the nominal interval, accounting for the owned jitter's lower bound."""

    require_provider_pace(pace)
    interrupt = _require_interrupt(interrupt)
    interval = _require_interval(interval)
    if minimum_delay_seconds is not None:
        minimum = _require_interval(minimum_delay_seconds)
        interval = max(interval, minimum / _JITTER_MINIMUM)
    result = await pace(interrupt, interval)
    if type(result) is not bool:
        raise ProviderPacingError("invalid_result")
    return result


async def paced_wait(
    stop_event: asyncio.Event | None,
    interval: float,
) -> bool:
    """Wait with jitter; return whether an optional stop authority interrupted."""

    stop_event = _require_interrupt(stop_event)
    interval = _require_interval(interval)
    delay = random.uniform(interval * _JITTER_MINIMUM, interval * _JITTER_MAXIMUM)
    if stop_event is None:
        await asyncio.sleep(delay)
        return False
    try:
        async with asyncio.timeout(delay):
            await stop_event.wait()
    except TimeoutError:
        return False
    return True
