"""Supervise provider operations through graceful drain and forced cutoff."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import sys
from typing import NoReturn, TypeAlias, TypeVar

from provider_core.task_boundary import contain_task_exit

import magnet_provider.provider_events as _events
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_pacing import (
    ProviderPace,
    call_provider_pace,
    require_provider_pace,
)
from magnet_provider.provider_status import ProviderStatusBoard, StatusPublishError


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
    initial_owner_cancellations: int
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
            exit_code = await contain_task_exit(operation, pace)
        except asyncio.CancelledError as error:
            if (
                self.owner is not None
                and self.owner.cancelling() > self.initial_owner_cancellations
            ):
                raise
            if self.stopping_siblings.is_set():
                raise
            self.record_outcome_and_stop_siblings(index, error)
        except BaseExceptionGroup as error:
            self.record_outcome_and_stop_siblings(index, error)
        except Exception as error:
            self.record_outcome_and_stop_siblings(index, error)
        if self.stop_event.is_set():
            self.outcomes[index] = exit_code
            return
        outcome = OperationExitedEarly() if exit_code == 0 else exit_code
        self.record_outcome_and_stop_siblings(index, outcome)

    def result(self) -> int:
        failures = tuple(outcome for outcome in self.outcomes if isinstance(outcome, BaseException))
        if len(failures) > 1 and any(isinstance(error, BaseExceptionGroup) for error in failures):
            raise BaseExceptionGroup("Provider operations ended with multiple exceptions.", failures)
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

    require_provider_pace(pace)
    # Deliver cancellation already pending before this group acquires children.
    await asyncio.sleep(0)
    owner = asyncio.current_task()
    state = _OperationGroupState(
        stop_event,
        owner,
        0 if owner is None else owner.cancelling(),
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

    require_provider_pace(pace)
    stop_event = status_board.stop_event
    cutoff_event = asyncio.Event()

    async def pace_with_shutdown_cutoff(
        interrupt: asyncio.Event | None,
        interval: float,
    ) -> bool:
        # None marks delay-only work that may drain through graceful stop. The
        # private cutoff still wakes it before effect-capable owners close.
        return await call_provider_pace(
            pace,
            cutoff_event if interrupt is None else interrupt,
            interval,
        )

    operation_task = asyncio.create_task(
        contain_task_exit(operation, pace_with_shutdown_cutoff),
        name=task_name,
    )
    stop_waiter = asyncio.create_task(stop_event.wait(), name="provider-stop")
    cancellation: asyncio.CancelledError | None = None
    operation_classified = False
    try:
        done, _ = await asyncio.wait(
            (operation_task, stop_waiter),
            return_when=asyncio.FIRST_COMPLETED,
        )
        stop_observed = stop_waiter in done
        if not stop_observed:
            stop_waiter.cancel()
            join_cancellation = await _join_task(stop_waiter)
            if join_cancellation is not None:
                raise join_cancellation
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
            except StatusPublishError as error:
                event_logging.emit(_events.StatusPublishFailed(detail=core_failure_diagnostic(error)))
                raise ProcessOperationFailed from None
            drain = asyncio.timeout(shutdown_drain_timeout)
            try:
                async with drain:
                    # Drain waits for termination only. Classify the task's
                    # result below through the same process-failure boundary.
                    await asyncio.wait((operation_task,))
            except TimeoutError:
                event_logging.emit(_events.ShutdownForced())
                cutoff_event.set()
                close_failure: BaseException | None = None
                try:
                    await force_close()
                except BaseException as error:
                    close_failure = error
                join_cancellation = await _join_task(operation_task)
                if close_failure is not None:
                    operation_classified = True
                    try:
                        operation_task.result()
                    except BaseException as error:
                        failures = (close_failure, error)
                        if join_cancellation is not None:
                            failures += (join_cancellation,)
                        raise BaseExceptionGroup("Provider shutdown and operation failures.", failures) from None
                    if join_cancellation is not None:
                        raise BaseExceptionGroup("Provider shutdown failure and cancellation.", (close_failure, join_cancellation)) from None
                    raise close_failure
                if join_cancellation is not None:
                    raise join_cancellation
                # The cutoff requests cleanup; classify the original task's
                # eventual result or failure through the common boundary below.
        operation_classified = True
        operation_error = (
            None if operation_task.cancelled() else operation_task.exception()
        )
        if operation_task.cancelled() or operation_error is not None:
            try:
                if operation_error is not None:
                    raise operation_error
                try:
                    operation_task.result()
                except asyncio.CancelledError as child:
                    raise ProcessOperationFailed from child
            except BaseException:
                # Reporting failures need the completed operation as active
                # exception context; extracting task.exception() alone loses it.
                event_logging.emit(_events.ProviderOperationsFailed())
                try:
                    status_board.publish_fatal()
                except StatusPublishError as error:
                    event_logging.emit(_events.StatusPublishFailed(detail=core_failure_diagnostic(error)))
                raise
        return operation_task.result()
    except asyncio.CancelledError as error:
        cancellation = error
        raise
    finally:
        active_failure = sys.exception()
        stop_waiter.cancel()
        join_cancellation = await _join_task(stop_waiter)
        if cancellation is None:
            cancellation = join_cancellation
        force_close_error: BaseException | None = None
        operation_failure: BaseException | None = None
        joined_operation = False
        if not operation_task.done():
            joined_operation = True
            stop_event.set()
            cutoff_event.set()
            try:
                await force_close()
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error
            except BaseException as error:
                force_close_error = error
            finally:
                join_cancellation = await _join_task(operation_task)
                if cancellation is None:
                    cancellation = join_cancellation
        if cancellation is not None:
            try:
                operation_task.result()
            except BaseException as error:
                operation_failure = error
            if operation_failure is not None:
                failures = tuple(error for error in (cancellation, operation_failure, force_close_error) if error is not None)
                raise BaseExceptionGroup("Provider cancellation and owned shutdown failures.", failures) from None
            if force_close_error is not None:
                try:
                    raise force_close_error
                except BaseException:
                    raise cancellation
            raise cancellation
        if joined_operation or (active_failure is not None and not operation_classified):
            try:
                operation_task.result()
            except BaseException as error:
                operation_failure = error
            if operation_failure is not None:
                failures = tuple(error for error in (active_failure, operation_failure, force_close_error) if error is not None)
                if len(failures) > 1:
                    raise BaseExceptionGroup("Provider failure and owned shutdown failures.", failures) from None
                raise operation_failure
        if force_close_error is not None:
            raise force_close_error


async def _join_task(
    task: asyncio.Task[object],
) -> asyncio.CancelledError | None:
    """Join sole-owned work and retain cancellation delivered to its owner."""

    owner = asyncio.current_task()
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        cancellation_count = 0 if owner is None else owner.cancelling()
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if (
                cancellation is None
                and owner is not None
                and owner.cancelling() > cancellation_count
            ):
                cancellation = error
            continue
        except (Exception, BaseExceptionGroup):
            break
    return cancellation
