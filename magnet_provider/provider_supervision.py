"""Supervise provider operations through graceful drain and forced cutoff."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import random
from typing import NoReturn, TypeAlias, TypeVar

from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_status import ProviderStatusBoard, StatusPublishError


ProviderPace: TypeAlias = Callable[
    [asyncio.Event | None, float], Awaitable[bool]
]
_OperationResult = TypeVar("_OperationResult")
ProviderOperation: TypeAlias = Callable[
    [ProviderPace], Awaitable[_OperationResult]
]


class ProcessOperationFailed(RuntimeError):
    """A process-owned operation could not reach its native result."""


class _OperationGroupStop(RuntimeError):
    """One process operation decided the outcome and its siblings must stop."""


class OperationExitedEarly(RuntimeError):
    """A process operation returned while the provider was still serving."""


@dataclass(slots=True)
class _OperationGroupState:
    stop_event: asyncio.Event
    owner: asyncio.Task[object] | None
    # None remains when a sibling interruption prevents a native outcome.
    outcomes: list[int | BaseException | None]
    stopping_siblings: asyncio.Event = field(default_factory=asyncio.Event)

    def record_outcome_and_stop_siblings(
        self, index: int, outcome: int | BaseException
    ) -> NoReturn:
        self.outcomes[index] = outcome
        self.stopping_siblings.set()
        raise _OperationGroupStop

    async def run(
        self, index: int, operation: ProviderOperation[int], pace: ProviderPace
    ) -> None:
        try:
            exit_code = await operation(pace)
        except asyncio.CancelledError as error:
            if self.owner is not None and self.owner.cancelling():
                raise
            if self.stopping_siblings.is_set():
                raise
            self.record_outcome_and_stop_siblings(index, error)
        except Exception as error:
            self.record_outcome_and_stop_siblings(index, error)
        if self.stop_event.is_set():
            self.outcomes[index] = exit_code
            return
        outcome = OperationExitedEarly() if exit_code == 0 else exit_code
        self.record_outcome_and_stop_siblings(index, outcome)

    def result(self) -> int:
        has_nonzero_exit = False
        for outcome in self.outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None and outcome != 0:
                has_nonzero_exit = True
        return 1 if has_nonzero_exit else 0


async def run_process_operations(
    pace: ProviderPace,
    *,
    operations: tuple[tuple[str, ProviderOperation[int]], ...],
    stop_event: asyncio.Event,
) -> int:
    """Join every process operation and preserve declared failure precedence."""

    state = _OperationGroupState(
        stop_event,
        asyncio.current_task(),
        [None] * len(operations),
    )

    try:
        async with asyncio.TaskGroup() as tasks:
            for index, (key, operation) in enumerate(operations):
                tasks.create_task(
                    state.run(index, operation, pace),
                    name=f"provider-operation:{key}",
                )
    except* _OperationGroupStop:
        pass
    return state.result()


async def run_with_shutdown_drain(
    operation: ProviderOperation[_OperationResult],
    *,
    pace: ProviderPace,
    task_name: str,
    status_board: ProviderStatusBoard,
    shutdown_drain_timeout: float,
    force_close: Callable[[], Awaitable[None]],
) -> _OperationResult:
    """Own graceful drain and forced cutoff without knowing operation policy."""

    stop_event = status_board.stop_event
    cutoff_event = asyncio.Event()

    async def pace_with_shutdown_cutoff(
        interrupt: asyncio.Event | None,
        interval: float,
    ) -> bool:
        # None marks delay-only work that may drain through graceful stop. The
        # private cutoff still wakes it before effect-capable owners close.
        return await pace(
            cutoff_event if interrupt is None else interrupt,
            interval,
        )

    operation_task = asyncio.create_task(
        operation(pace_with_shutdown_cutoff),
        name=task_name,
    )
    stop_waiter = asyncio.create_task(stop_event.wait(), name="provider-stop")
    try:
        done, _ = await asyncio.wait(
            (operation_task, stop_waiter),
            return_when=asyncio.FIRST_COMPLETED,
        )
        stop_observed = stop_waiter in done
        if not stop_observed:
            stop_waiter.cancel()
            await _join_task(stop_waiter)
            # A signal can land after the operation wins but before its stop
            # waiter is joined. Preserve the observable stopping transition.
            stop_observed = stop_event.is_set()
        # A provider may run for a long time. Sample policy when its operation
        # or stop is observed, so this shutdown decision is internally
        # consistent without freezing logging policy at process startup.
        event_logging = ProviderEventLogging.load()
        if stop_observed:
            try:
                status_board.publish_stopping()
            except StatusPublishError:
                provider_event = "status_publish_failed"
                event_logging.status_publish_failed(f"{provider_event=}")
                raise ProcessOperationFailed from None
            drain = asyncio.timeout(shutdown_drain_timeout)
            try:
                async with drain:
                    # Drain waits for termination only. Classify the task's
                    # result below through the same process-failure boundary.
                    await asyncio.wait((operation_task,))
            except TimeoutError:
                provider_event = "shutdown_forced"
                event_logging.shutdown_forced(f"{provider_event=}")
                cutoff_event.set()
                try:
                    await force_close()
                finally:
                    await _join_task(operation_task)
                raise ProcessOperationFailed from None
        operation_error = (
            None if operation_task.cancelled() else operation_task.exception()
        )
        if operation_task.cancelled() or operation_error is not None:
            provider_event = "provider_operations_failed"
            event_logging.provider_operations_failed(f"{provider_event=}")
            try:
                status_board.publish_fatal()
            except StatusPublishError:
                provider_event = "status_publish_failed"
                event_logging.status_publish_failed(f"{provider_event=}")
            if operation_error is not None:
                raise operation_error
            raise ProcessOperationFailed from None
        return operation_task.result()
    finally:
        stop_waiter.cancel()
        await _join_task(stop_waiter)
        if not operation_task.done():
            stop_event.set()
            cutoff_event.set()
            await force_close()
            await _join_task(operation_task)


async def paced_wait(
    stop_event: asyncio.Event | None,
    interval: float,
) -> bool:
    """Wait with jitter; return whether an optional stop authority interrupted."""

    delay = random.uniform(interval * 0.8, interval * 1.2)
    if stop_event is None:
        await asyncio.sleep(delay)
        return False
    try:
        async with asyncio.timeout(delay):
            await stop_event.wait()
    except TimeoutError:
        return False
    return True


async def _join_task(task: asyncio.Task[object]) -> None:
    """Join sole-owned cleanup while consuming cancellation at this boundary."""

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
