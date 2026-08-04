"""Own authoritative ExecutionAttempt observation and cancellation races.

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
from typing import TypeAlias

import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.attempt_read import (
    AttemptReadResponseDrift,
    AttemptSnapshot,
    InvalidAttemptReadResponse,
    parse_attempt_read_response,
)


AttemptObservationAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
AttemptObservationWait: TypeAlias = Callable[[], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class JobCancellationObserved:
    """Server A authoritatively reports cancellation of the owning Job."""


@dataclass(frozen=True, slots=True)
class AttemptTerminalObserved:
    """The Attempt or owning Job no longer permits local work."""

    attempt_state: str
    job_state: str

    @property
    def failure_reason(self) -> str:
        return f"attempt_{self.attempt_state}_job_{self.job_state}"


ClosedAttemptObservation: TypeAlias = (
    JobCancellationObserved | AttemptTerminalObserved
)


class AttemptObservationError(RuntimeError):
    """The observation campaign failed with one bounded internal reason."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"attempt observation stopped: {reason}")


@dataclass(frozen=True, slots=True)
class _AttemptActiveObserved:
    """The Attempt remains in progress under a submitted Job."""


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
                if type(result) not in {
                    JobCancellationObserved,
                    AttemptTerminalObserved,
                }:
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
    provider_client: _provider_protocol.ProviderAttemptReadClient,
    execution_attempt_ref: str,
    job_ref: str,
    report_availability: AttemptObservationAvailability,
    wait_before_observation: AttemptObservationWait,
    maximum_observation_gap_seconds: float,
) -> RunningAttemptObservation | ClosedAttemptObservation:
    """Require one active snapshot, then observe until the lifecycle closes."""

    provider_client = _provider_protocol.require_provider_attempt_read_client(
        provider_client
    )
    _require_maximum_gap(maximum_observation_gap_seconds)
    initial_read_unavailable = False
    initial_deadline = (
        asyncio.get_running_loop().time() + maximum_observation_gap_seconds
    )
    while True:
        try:
            async with asyncio.timeout_at(initial_deadline):
                observation = await _read_attempt_observation(
                    provider_client=provider_client,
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
            break
        if not initial_read_unavailable:
            initial_read_unavailable = True
            if not await _report_availability(report_availability, False):
                raise AttemptObservationError("control_stopped")

    task = asyncio.create_task(
        _observe_attempt(
            provider_client=provider_client,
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


async def resolve_completion_conflict_as_job_cancellation(
    *,
    provider_client: _provider_protocol.ProviderAttemptReadClient,
    execution_attempt_ref: str,
    job_ref: str,
) -> JobCancellationObserved | None:
    """Resolve only an authoritative late-cancellation cause for completion."""

    provider_client = _provider_protocol.require_provider_attempt_read_client(
        provider_client
    )
    observation = await _read_attempt_observation(
        provider_client=provider_client,
        execution_attempt_ref=execution_attempt_ref,
        job_ref=job_ref,
    )
    if observation is None:
        raise AttemptObservationError("outcome_unavailable")
    if type(observation) is JobCancellationObserved:
        return observation
    return None


async def _observe_attempt(
    *,
    provider_client: _provider_protocol.ProviderAttemptReadClient,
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
                    provider_client=provider_client,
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
    provider_client: _provider_protocol.ProviderAttemptReadClient,
    execution_attempt_ref: str,
    job_ref: str,
) -> _AttemptObservation | None:
    outcome: object = None
    delivery_failed = False
    try:
        outcome = await provider_client.read_execution_attempt(
            execution_attempt_ref
        )
    except Exception:
        delivery_failed = True
    if delivery_failed:
        raise AttemptObservationError("delivery_exception")
    if type(outcome) is _provider_protocol.ExecutionAttemptReadUnavailable:
        return None
    if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
        raise AttemptObservationError("attempt_not_found")
    if type(outcome) is _provider_protocol.ProviderProtocolFailure:
        raise AttemptObservationError(f"protocol_{outcome.reason.value}")
    if type(outcome) is not bytes:
        raise AttemptObservationError("outcome_type")

    snapshot: AttemptSnapshot | None = None
    parse_failure_reason: str | None = None
    try:
        snapshot = parse_attempt_read_response(
            outcome,
            expected_execution_attempt_ref=execution_attempt_ref,
            expected_job_ref=job_ref,
        )
    except InvalidAttemptReadResponse as error:
        parse_failure_reason = f"invalid_response_{error.reason}"
    except AttemptReadResponseDrift as error:
        parse_failure_reason = f"response_drift_{error.reason}"
    if parse_failure_reason is not None:
        raise AttemptObservationError(parse_failure_reason)
    if snapshot is None:
        raise AttemptObservationError("parser_result")
    return _interpret_snapshot(snapshot)


def _interpret_snapshot(snapshot: AttemptSnapshot, /) -> _AttemptObservation:
    if (
        snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "submitted"
    ):
        return _AttemptActiveObserved()
    if (
        snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "cancelled"
    ):
        return JobCancellationObserved()
    return AttemptTerminalObserved(
        attempt_state=snapshot.attempt_state,
        job_state=snapshot.job_state,
    )


def _require_maximum_gap(value: float, /) -> None:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or value <= 0
    ):
        raise AttemptObservationError("invalid_maximum_gap")


async def _wait(callback: AttemptObservationWait, /) -> bool:
    result: object = None
    callback_failed = False
    try:
        result = await callback()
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
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass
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
    owner_cancelled = owner is not None and owner.cancelling() > 0
    return failed, owner_cancelled
