"""Own authoritative ExecutionAttempt observation and lifecycle closure.

This module is the sole owner of bounded Attempt snapshot reads, response
classification, lifecycle interpretation, observation availability, pacing,
and cancellation-safe observer shutdown. It deliberately knows nothing about
analysis lanes, processors, terminal storage, or process shutdown.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import math
from typing import TypeAlias, get_args

from provider_core.api import ApiFailure, ProviderAPI
from provider_core.attempt_response import AttemptObservation

import magnet_provider.provider_events as _events
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.provider_event_logging import ProviderEventLogging


AttemptObservationAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
AttemptObservationWait: TypeAlias = Callable[[float | None], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class JobCancellationObserved:
    """Server A authoritatively reports cancellation of the owning Job."""


@dataclass(frozen=True, slots=True)
class AttemptExpiredObserved:
    """Server A authoritatively expired the Attempt."""


@dataclass(frozen=True, slots=True)
class AttemptTerminalObserved:
    """The Attempt is terminal in one authoritative lifecycle snapshot."""

    attempt_state: str
    job_state: str


@dataclass(frozen=True, slots=True)
class AttemptNotFoundObserved:
    """The API no longer has the Attempt that this operation started."""


ClosedAttemptObservation: TypeAlias = (
    JobCancellationObserved
    | AttemptExpiredObserved
    | AttemptTerminalObserved
    | AttemptNotFoundObserved
)
_CLOSED_ATTEMPT_OBSERVATION_TYPES = get_args(ClosedAttemptObservation)


class AttemptObservationError(RuntimeError):
    """The observation campaign failed with one bounded internal reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt observation stopped: {reason}")


@dataclass(frozen=True, slots=True)
class _AttemptActiveObserved:
    """The Attempt remains in progress under an open or closed Job."""


_AttemptObservation: TypeAlias = (
    _AttemptActiveObserved | ClosedAttemptObservation
)


class RunningAttemptObservation:
    """Own one background observation task through explicit safe closure."""

    __slots__ = ("_closed", "_error_reason", "_result", "_task")

    def __init__(
        self,
        task: asyncio.Task[ClosedAttemptObservation],
        /,
    ) -> None:
        self._task = task
        self._closed = False
        self._result: ClosedAttemptObservation | None = None
        self._error_reason: str | None = None

    @property
    def completion(self) -> asyncio.Task[ClosedAttemptObservation]:
        """Expose completion for a race without transferring shutdown ownership."""

        return self._task

    async def aclose(self) -> ClosedAttemptObservation | None:
        """Cancel and join the observer, preserving owner cancellation."""

        if self._closed:
            return self._closed_result()

        task = self._task
        cancellation_requested = not task.done()
        if cancellation_requested:
            task.cancel()
        failed_to_stop, owner_cancelled = await _join_after_cancel(
            task,
            cancellation_requested=cancellation_requested,
        )
        if failed_to_stop:
            self._error_reason = "observer_stop_failed"
        elif task.cancelled():
            self._result = None
        else:
            try:
                result = task.result()
            except AttemptObservationError as error:
                self._error_reason = error.reason
            except Exception:
                self._error_reason = "observer_exception"
            else:
                if type(result) not in _CLOSED_ATTEMPT_OBSERVATION_TYPES:
                    self._error_reason = "observer_result"
                else:
                    self._result = result
        self._closed = True
        if owner_cancelled:
            raise asyncio.CancelledError
        return self._closed_result()

    def _closed_result(self) -> ClosedAttemptObservation | None:
        error_reason = self._error_reason
        if error_reason is not None:
            raise AttemptObservationError(error_reason)
        return self._result


async def begin_attempt_observation(
    *,
    observation_api: ProviderAPI,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    execution_attempt_ref: str,
    job_ref: str,
    report_availability: AttemptObservationAvailability,
    wait_before_observation: AttemptObservationWait,
    maximum_observation_gap_seconds: float,
) -> RunningAttemptObservation | ClosedAttemptObservation:
    """Require one active snapshot, then observe until the lifecycle closes."""

    closed = await wait_for_active_attempt(
        observation_api=observation_api,
        event_logging=event_logging,
        provider_attempt_key=provider_attempt_key,
        execution_attempt_ref=execution_attempt_ref,
        job_ref=job_ref,
        report_availability=report_availability,
        wait_before_observation=wait_before_observation,
        maximum_observation_gap_seconds=maximum_observation_gap_seconds,
    )
    if closed is not None:
        return closed

    task = asyncio.create_task(
        _observe_attempt(
            observation_api=observation_api,
            event_logging=event_logging,
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            job_ref=job_ref,
            report_availability=report_availability,
            wait_before_observation=wait_before_observation,
            last_success_at=asyncio.get_running_loop().time(),
            maximum_observation_gap_seconds=maximum_observation_gap_seconds,
        ),
        name="provider-attempt-observation",
    )
    return RunningAttemptObservation(task)


async def wait_for_active_attempt(
    *,
    observation_api: ProviderAPI,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    execution_attempt_ref: str,
    job_ref: str,
    report_availability: AttemptObservationAvailability,
    wait_before_observation: AttemptObservationWait,
    maximum_observation_gap_seconds: float,
) -> ClosedAttemptObservation | None:
    """Obtain a fresh allowed snapshot before the caller enters an effect."""

    _require_maximum_gap(maximum_observation_gap_seconds)
    initial_read_unavailable = False
    initial_deadline = (
        asyncio.get_running_loop().time() + maximum_observation_gap_seconds
    )
    while True:
        try:
            async with asyncio.timeout_at(initial_deadline):
                observation = await _read_attempt_observation(
                    observation_api=observation_api,
                    event_logging=event_logging,
                    provider_attempt_key=provider_attempt_key,
                    wait_before_observation=wait_before_observation,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=job_ref,
                )
                if observation is None and not await _wait(
                    wait_before_observation
                ):
                    raise AttemptObservationError("control_stopped")
        except TimeoutError:
            raise AttemptObservationError("unavailable_too_long") from None
        if observation is not None:
            if type(observation) is not _AttemptActiveObserved:
                return observation
            if initial_read_unavailable and not await _report_availability(
                report_availability,
                True,
            ):
                raise AttemptObservationError("control_stopped")
            return None
        if not initial_read_unavailable:
            initial_read_unavailable = True
            if not await _report_availability(report_availability, False):
                raise AttemptObservationError("control_stopped")



async def _observe_attempt(
    *,
    observation_api: ProviderAPI,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    execution_attempt_ref: str,
    job_ref: str,
    report_availability: AttemptObservationAvailability,
    wait_before_observation: AttemptObservationWait,
    last_success_at: float,
    maximum_observation_gap_seconds: float,
) -> ClosedAttemptObservation:
    unavailable = False
    deadline = last_success_at + maximum_observation_gap_seconds
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                if not await _wait(wait_before_observation):
                    raise AttemptObservationError("control_stopped")
                observation = await _read_attempt_observation(
                    observation_api=observation_api,
                    event_logging=event_logging,
                    provider_attempt_key=provider_attempt_key,
                    wait_before_observation=wait_before_observation,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=job_ref,
                )
        except TimeoutError:
            raise AttemptObservationError("unavailable_too_long") from None
        if observation is None:
            if not unavailable:
                unavailable = True
                if not await _report_availability(report_availability, False):
                    raise AttemptObservationError("control_stopped")
            continue
        if unavailable and type(observation) is _AttemptActiveObserved:
            unavailable = False
            if not await _report_availability(report_availability, True):
                raise AttemptObservationError("control_stopped")
        deadline = (
            asyncio.get_running_loop().time()
            + maximum_observation_gap_seconds
        )
        if type(observation) is not _AttemptActiveObserved:
            return observation


async def _read_attempt_observation(
    *,
    observation_api: ProviderAPI,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    wait_before_observation: AttemptObservationWait,
    execution_attempt_ref: str,
    job_ref: str,
) -> _AttemptObservation | None:
    failure_reason = None
    try:
        snapshot = await observation_api.read_attempt(
            execution_attempt_ref, job_ref=job_ref, owner=observation_api,
        )
    except asyncio.CancelledError:
        try:
            await observation_api.retire(owner=observation_api)
        except Exception as retirement_error:
            try:
                event_logging.emit(_events.AttemptObservationReadFailed(
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    detail=core_failure_diagnostic(retirement_error),
                ))
            finally:
                raise AttemptObservationError("api_retirement_failed") from None
        raise
    except ApiFailure as error:
        try:
            await observation_api.retire(owner=observation_api)
        except Exception as retirement_error:
            event_logging.emit(_events.AttemptObservationReadFailed(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                detail=core_failure_diagnostic(retirement_error),
            ))
            failure_reason = "api_retirement_failed"
        else:
            event_logging.emit(_events.AttemptObservationReadFailed(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                detail=core_failure_diagnostic(error),
            ))
            if error.status == 404 and error.problem_code == "resource_not_found":
                return AttemptNotFoundObserved()
            if observation_api.can_retry_read(error):
                minimum_delay = error.retry_after_seconds
                if minimum_delay and not await _wait(wait_before_observation, minimum_delay):
                    failure_reason = "control_stopped"
                else:
                    return None
            else:
                failure_reason = "api_read_failed"
    except Exception:
        failure_reason = "delivery_exception"
    if failure_reason is not None:
        # Private response/transport causes were projected above. The lifecycle
        # controller retains only the closed reason, not those exception links.
        raise AttemptObservationError(failure_reason)
    return _interpret_snapshot(snapshot)


def _interpret_snapshot(snapshot: AttemptObservation, /) -> _AttemptObservation:
    if snapshot.state == "in_progress":
        if snapshot.job_state in {"open", "closed"}:
            return _AttemptActiveObserved()
        if snapshot.job_state == "cancelled":
            return JobCancellationObserved()
    if snapshot.state == "expired":
        return AttemptExpiredObserved()
    return AttemptTerminalObserved(
        attempt_state=snapshot.state,
        job_state=snapshot.job_state,
    )


def _require_maximum_gap(value: float, /) -> None:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise AttemptObservationError("invalid_maximum_gap")


async def _wait(
    callback: AttemptObservationWait, minimum_delay_seconds: float | None = None,
) -> bool:
    result: object = None
    callback_failed = False
    try:
        if minimum_delay_seconds is None:
            result = await callback()
        else:
            result = await callback(minimum_delay_seconds)
    except Exception:
        callback_failed = True
    if callback_failed:
        raise AttemptObservationError("pacing_exception")
    if type(result) is not bool:
        raise AttemptObservationError("pacing_result")
    return result


async def _report_availability(
    callback: AttemptObservationAvailability,
    available: bool,
    /,
) -> bool:
    result: object = None
    callback_failed = False
    try:
        result = await callback(available)
    except Exception:
        callback_failed = True
    if callback_failed:
        raise AttemptObservationError("availability_callback_exception")
    if type(result) is not bool:
        raise AttemptObservationError("availability_callback_result")
    return result


async def _join_after_cancel(
    task: asyncio.Task[ClosedAttemptObservation],
    *,
    cancellation_requested: bool,
) -> tuple[bool, bool]:
    """Join the observer and preserve concurrent cancellation of its owner."""

    owner = asyncio.current_task()
    owner_cancelled = False
    try:
        await asyncio.sleep(0)
    except asyncio.CancelledError:
        owner_cancelled = True
    owner_cancellation_count = 0 if owner is None else owner.cancelling()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if (
                not task.done()
                or (
                    owner is not None
                    and owner.cancelling() > owner_cancellation_count
                )
            ):
                owner_cancelled = True
        except Exception:
            break
    try:
        task.result()
    except asyncio.CancelledError:
        failed = False
    except Exception:
        failed = cancellation_requested
    else:
        failed = False
    return failed, owner_cancelled
