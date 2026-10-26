"""Own immutable execution retry and progress reporting for one analysis request."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TypeAlias

import magnet_provider.analysis_contract as _analysis
import magnet_provider.attempt_progress as _attempt_progress
import magnet_provider.provider_events as _events
import magnet_provider.attempt_observation as _observation
from provider_core.api import ApiFailure, ProviderAPI
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.provider_event_logging import ProviderEventLogging

AnalysisAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
AnalysisRetryWait: TypeAlias = Callable[[], Awaitable[bool]]

AnalysisExecutionOutcome: TypeAlias = (
    _analysis.AnalysisSucceeded
    | _analysis.ClassifiedAnalysisFailure
    | _analysis.AnalysisIndeterminate
    | _observation.ClosedAttemptObservation
)


class AnalysisExecutionFailureReason(StrEnum):
    PROGRESS_REPORTING_FAILURE = "progress_reporting_failure"
    INVALID_OUTCOME_TYPE = "invalid_outcome_type"
    PROCESSOR_EXCEPTION = "processor_exception"
    AVAILABILITY_CALLBACK_EXCEPTION = "availability_callback_exception"
    AVAILABILITY_CALLBACK_RESULT = "availability_callback_result"
    RETRY_CALLBACK_EXCEPTION = "retry_callback_exception"
    RETRY_CALLBACK_RESULT = "retry_callback_result"
    UNEXPECTED_INTERNAL_EXCEPTION = "unexpected_internal_exception"


class AnalysisExecutionError(RuntimeError):
    def __init__(self, reason: AnalysisExecutionFailureReason) -> None:
        if type(reason) is not AnalysisExecutionFailureReason:
            raise TypeError("reason must be AnalysisExecutionFailureReason")
        self.reason = reason
        super().__init__(f"analysis execution failed: {reason.value}")


class _ProgressReportingError(RuntimeError):
    """A progress-reporting sequence cannot be projected as analysis result."""


class _AttemptClosedDuringProgress(Exception):
    """Return authoritative lifecycle closure through the execution owner."""

    def __init__(self, observation: _observation.ClosedAttemptObservation) -> None:
        self.observation = observation
        super().__init__("Attempt closed before the next analysis effect")


@dataclass(slots=True)
class _AttemptProgressState:
    last_attempted_phase: _attempt_progress.AttemptProgressPhase | None = None
    last_attempted_condition_code: str | None = None


@dataclass(frozen=True, slots=True, eq=False)
class _BoundAttemptProgressReporter:
    """Own mutable progress state for one immutable Attempt identity."""

    progress_api: ProviderAPI = field(repr=False)
    job_ref: str
    report_observation_availability: _observation.AttemptObservationAvailability = field(repr=False)
    wait_before_observation: _observation.AttemptObservationWait = field(repr=False)
    maximum_observation_gap_seconds: float
    event_logging: ProviderEventLogging = field(repr=False)
    provider_attempt_key: str
    execution_attempt_ref: str
    _state: _AttemptProgressState = field(
        default_factory=_AttemptProgressState,
        init=False,
        repr=False,
        compare=False,
    )

    async def report(self, phase: _attempt_progress.AttemptProgressPhase, /) -> None:
        if type(phase) is not _attempt_progress.AttemptProgressPhase:
            raise _ProgressReportingError
        if self._state.last_attempted_phase is _attempt_progress.AttemptProgressPhase.RUNNING:
            if phase is not _attempt_progress.AttemptProgressPhase.RUNNING:
                raise _ProgressReportingError
        if phase is self._state.last_attempted_phase:
            return
        await self._submit(phase, self._state.last_attempted_condition_code, phase_report=True)

    async def report_condition(self, condition_code: str | None, /) -> None:
        phase = self._state.last_attempted_phase
        if phase is None:
            raise _ProgressReportingError
        if condition_code == self._state.last_attempted_condition_code:
            return
        await self._submit(phase, condition_code, phase_report=False)

    async def _submit(
        self,
        phase: _attempt_progress.AttemptProgressPhase,
        condition_code: str | None,
        *,
        phase_report: bool,
    ) -> None:
        # Conditions are advisory. Keep the latest intended snapshot even if
        # its receipt is lost, so later phases never replay obsolete intent.
        self._state.last_attempted_phase = phase
        self._state.last_attempted_condition_code = condition_code
        api = self.progress_api
        try:
            receipt = await api.progress_attempt(
                self.execution_attempt_ref, phase=phase.value,
                condition_code=condition_code, owner=api,
            )
        except asyncio.CancelledError:
            try:
                await api.retire(owner=api)
            except Exception as retirement_error:
                try:
                    self._report_unconfirmed(phase, condition_code, retirement_error)
                finally:
                    raise _ProgressReportingError from None
            raise
        except ApiFailure as error:
            try:
                await api.retire(owner=api)
            except Exception as retirement_error:
                self._report_unconfirmed(phase, condition_code, retirement_error)
                raise _ProgressReportingError from None
            self._report_unconfirmed(phase, condition_code, error)
            if phase_report and condition_code is None:
                recoverable = api.can_defer_phase_progress(
                    error, execution_attempt_ref=self.execution_attempt_ref,
                )
            else:
                recoverable = api.can_retry_condition(
                    error, execution_attempt_ref=self.execution_attempt_ref,
                )
            lifecycle_refusal = error.problem_code in {
                "resource_not_found", "execution_attempt_progress_terminal",
            }
            if not recoverable and not lifecycle_refusal:
                raise _ProgressReportingError from None
            if phase_report or lifecycle_refusal:
                closed = await _observation.wait_for_active_attempt(
                    observation_api=api, event_logging=self.event_logging,
                    provider_attempt_key=self.provider_attempt_key,
                    execution_attempt_ref=self.execution_attempt_ref, job_ref=self.job_ref,
                    report_availability=self.report_observation_availability,
                    wait_before_observation=self.wait_before_observation,
                    maximum_observation_gap_seconds=self.maximum_observation_gap_seconds,
                )
                if closed is not None:
                    raise _AttemptClosedDuringProgress(closed)
                if lifecycle_refusal:
                    raise _ProgressReportingError from None
            return
        except Exception:
            raise _ProgressReportingError from None
        self.event_logging.emit(_events.ProgressConfirmed(
            provider_attempt_key=self.provider_attempt_key,
            execution_attempt_ref=self.execution_attempt_ref,
            phase=phase, condition_code=condition_code, updated_at=receipt.updated_at,
        ))

    def _report_unconfirmed(self, phase, condition_code, error) -> None:
        try:
            self.event_logging.emit(_events.ProgressUnconfirmed(
                bound_provider_attempt_key=self.provider_attempt_key,
                bound_execution_attempt_ref=self.execution_attempt_ref,
                phase=phase, delivery_condition_code=condition_code,
                reason="api_failure", detail=core_failure_diagnostic(error),
            ))
        except Exception:
            raise _ProgressReportingError from None


async def execute_analysis_until_available(
    request: _analysis.AnalysisRequest,
    /,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    analysis_kind_ref: str,
    execution_attempt_ref: str,
    progress_api: ProviderAPI,
    report_observation_availability: _observation.AttemptObservationAvailability,
    wait_before_observation: _observation.AttemptObservationWait,
    maximum_observation_gap_seconds: float,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    report_availability: AnalysisAvailability,
    wait_before_retry: AnalysisRetryWait,
) -> AnalysisExecutionOutcome:
    """Validate and sanitize one processor-execution campaign."""

    if type(request) is not _analysis.AnalysisRequest:
        raise TypeError("request must be AnalysisRequest")
    if type(event_logging) is not ProviderEventLogging:
        raise TypeError("event_logging must be ProviderEventLogging")
    if type(implementation_ref) is not str:
        raise TypeError("implementation_ref must be str")
    if type(analysis_kind_ref) is not str:
        raise TypeError("analysis_kind_ref must be str")
    if type(execution_attempt_ref) is not str:
        raise TypeError("execution_attempt_ref must be str")

    analysis_processor = _analysis.require_provider_analysis_processor(
        analysis_processor
    )
    if not callable(report_availability):
        raise TypeError("report_availability must be callable")
    if not callable(wait_before_retry):
        raise TypeError("wait_before_retry must be callable")

    operation = _execute_analysis_until_available(
        request,
        event_logging=event_logging,
        implementation_ref=implementation_ref,
        analysis_kind_ref=analysis_kind_ref,
        execution_attempt_ref=execution_attempt_ref,
        progress_api=progress_api,
        report_observation_availability=report_observation_availability,
        wait_before_observation=wait_before_observation,
        maximum_observation_gap_seconds=maximum_observation_gap_seconds,
        analysis_processor=analysis_processor,
        report_availability=report_availability,
        wait_before_retry=wait_before_retry,
    )
    del request, event_logging, implementation_ref, analysis_kind_ref
    del execution_attempt_ref, progress_api, analysis_processor
    del report_observation_availability, wait_before_observation
    del report_availability, wait_before_retry
    try:
        return await operation
    except _observation.AttemptObservationError as error:
        observation_reason = error.reason
        reason = None
    except AnalysisExecutionError as error:
        reason = error.reason
    except Exception:
        reason = AnalysisExecutionFailureReason.UNEXPECTED_INTERNAL_EXCEPTION
    finally:
        del operation
    if reason is None:
        raise _observation.AttemptObservationError(observation_reason) from None
    raise AnalysisExecutionError(reason) from None


async def _report_availability(
    callback: AnalysisAvailability,
    available: bool,
    /,
) -> bool:
    try:
        result = await callback(available)
    except Exception:
        raise AnalysisExecutionError(
            AnalysisExecutionFailureReason.AVAILABILITY_CALLBACK_EXCEPTION
        ) from None
    if type(result) is not bool:
        raise AnalysisExecutionError(
            AnalysisExecutionFailureReason.AVAILABILITY_CALLBACK_RESULT
        )
    return result


async def _wait_before_retry(
    callback: AnalysisRetryWait,
    /,
) -> bool:
    try:
        result = await callback()
    except Exception:
        raise AnalysisExecutionError(
            AnalysisExecutionFailureReason.RETRY_CALLBACK_EXCEPTION
        ) from None
    if type(result) is not bool:
        raise AnalysisExecutionError(
            AnalysisExecutionFailureReason.RETRY_CALLBACK_RESULT
        )
    return result


async def _execute_analysis_until_available(
    request: _analysis.AnalysisRequest,
    /,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    analysis_kind_ref: str,
    execution_attempt_ref: str,
    progress_api: ProviderAPI,
    report_observation_availability: _observation.AttemptObservationAvailability,
    wait_before_observation: _observation.AttemptObservationWait,
    maximum_observation_gap_seconds: float,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    report_availability: AnalysisAvailability,
    wait_before_retry: AnalysisRetryWait,
) -> AnalysisExecutionOutcome:
    progress = _BoundAttemptProgressReporter(
        progress_api=progress_api,
        report_observation_availability=report_observation_availability,
        wait_before_observation=wait_before_observation,
        maximum_observation_gap_seconds=maximum_observation_gap_seconds,
        event_logging=event_logging,
        provider_attempt_key=request.provider_attempt_key,
        execution_attempt_ref=execution_attempt_ref,
        job_ref=request.job_input.identity.job_ref,
    )
    unavailability_kind: str | None = None
    retry_count = 0
    retry_started = False

    async def return_after_recovery(
        outcome: AnalysisExecutionOutcome,
    ) -> AnalysisExecutionOutcome:
        if unavailability_kind is None:
            return outcome
        available = await _report_availability(report_availability, True)
        if not available:
            event_logging.emit(
                _events.AnalysisRetryStoppedByControl(
                    provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    unavailability_kind=unavailability_kind,
                    retry_count=retry_count,
                    control_stage="recovery_publication",
                    implementation_ref=implementation_ref,
                    analysis_kind_ref=analysis_kind_ref,
                )
            )
            return _analysis.AnalysisIndeterminate()
        await progress.report_condition(None)
        event_logging.emit(
            _events.AnalysisRetryRecovered(
                provider_attempt_key=request.provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                unavailability_kind=unavailability_kind,
                retry_count=retry_count,
                implementation_ref=implementation_ref,
                analysis_kind_ref=analysis_kind_ref,
            )
        )
        return outcome

    try:
        while True:
            try:
                outcome: object = await analysis_processor.process(
                    request,
                    progress=progress,
                )
            except (_ProgressReportingError, _AttemptClosedDuringProgress, _observation.AttemptObservationError):
                raise
            except Exception:
                raise AnalysisExecutionError(
                    AnalysisExecutionFailureReason.PROCESSOR_EXCEPTION
                ) from None

            if type(outcome) not in (
                _analysis.AnalysisSucceeded,
                _analysis.ClassifiedAnalysisFailure,
                _analysis.AnalysisIndeterminate,
                _analysis.AnalysisUnavailable,
            ):
                del outcome
                event_logging.emit(
                    _events.AnalysisOutcomeInvalid(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
                raise AnalysisExecutionError(
                    AnalysisExecutionFailureReason.INVALID_OUTCOME_TYPE
                )

            if type(outcome) is _analysis.AnalysisSucceeded:
                return await return_after_recovery(outcome)
            if type(outcome) is _analysis.ClassifiedAnalysisFailure:
                return await return_after_recovery(outcome)
            if type(outcome) is _analysis.AnalysisIndeterminate:
                return await return_after_recovery(outcome)

            if unavailability_kind is None:
                unavailability_kind = outcome.kind
                available = await _report_availability(
                    report_availability,
                    False,
                )
                if not available:
                    event_logging.emit(
                        _events.AnalysisRetryStoppedByControl(
                            provider_attempt_key=request.provider_attempt_key,
                            execution_attempt_ref=execution_attempt_ref,
                            unavailability_kind=unavailability_kind,
                            retry_count=retry_count,
                            control_stage="unavailable_publication",
                            implementation_ref=implementation_ref,
                            analysis_kind_ref=analysis_kind_ref,
                        )
                    )
                    return _analysis.AnalysisIndeterminate()
                await progress.report_condition(unavailability_kind)
                event_logging.emit(
                    _events.AnalysisRetryStarted(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        unavailability_kind=unavailability_kind,
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
                retry_started = True
            elif unavailability_kind != outcome.kind:
                previous_unavailability_kind = unavailability_kind
                unavailability_kind = outcome.kind
                await progress.report_condition(unavailability_kind)
                event_logging.emit(
                    _events.AnalysisRetryKindChanged(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        previous_unavailability_kind=previous_unavailability_kind,
                        unavailability_kind=unavailability_kind,
                        retry_count=retry_count,
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )

            retry_count += 1
            keep_retrying = await _wait_before_retry(wait_before_retry)
            if not keep_retrying:
                event_logging.emit(
                    _events.AnalysisRetryStoppedByControl(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        unavailability_kind=unavailability_kind,
                        retry_count=retry_count,
                        control_stage="retry_wait",
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
                return _analysis.AnalysisIndeterminate()
    except _AttemptClosedDuringProgress as closed:
        return closed.observation
    except _ProgressReportingError:
        raise AnalysisExecutionError(
            AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE
        ) from None
    except asyncio.CancelledError:
        if retry_started:
            try:
                event_logging.emit(
                    _events.AnalysisRetryCancelled(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        unavailability_kind=unavailability_kind,
                        retry_count=retry_count,
                        control_stage="task_cancelled",
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
            except Exception:
                pass
        raise
