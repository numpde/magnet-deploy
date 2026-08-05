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
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.provider_event_logging import ProviderEventLogging

AnalysisAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
AnalysisRetryWait: TypeAlias = Callable[[], Awaitable[bool]]

AnalysisExecutionOutcome: TypeAlias = (
    _analysis.AnalysisSucceeded
    | _analysis.ClassifiedAnalysisFailure
    | _analysis.AnalysisIndeterminate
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


class _ProgressAdapterRaised(_ProgressReportingError):
    """Provider-adapter progress mutation failed before durable evidence."""


@dataclass(slots=True)
class _AttemptProgressState:
    last_attempted_phase: _attempt_progress.AttemptProgressPhase | None = None
    last_attempted_condition_code: str | None = None


@dataclass(frozen=True, slots=True)
class _BoundAttemptProgressReporter:
    """Bind progress commands to one immutable attempt."""

    provider_client: _provider_protocol.ProviderAttemptProgressClient
    event_logging: ProviderEventLogging
    provider_attempt_key: str
    execution_attempt_ref: str
    _state: _AttemptProgressState = field(
        default_factory=_AttemptProgressState,
        init=False,
        repr=False,
        compare=False,
    )

    async def report(self, phase: _attempt_progress.AttemptProgressPhase, /) -> None:
        if self._state.last_attempted_phase is _attempt_progress.AttemptProgressPhase.RUNNING:
            if phase is not _attempt_progress.AttemptProgressPhase.RUNNING:
                raise _ProgressReportingError
        try:
            command = _attempt_progress.prepare_attempt_progress(
                execution_attempt_ref=self.execution_attempt_ref,
                phase=phase,
                condition_code=self._state.last_attempted_condition_code,
            )
        except _attempt_progress.AttemptProgressError:
            raise _ProgressReportingError

        if (
            phase is self._state.last_attempted_phase
            and command.condition_code == self._state.last_attempted_condition_code
        ):
            return

        await self._submit(command)

    async def report_condition(self, condition_code: str | None, /) -> None:
        phase = self._state.last_attempted_phase
        if phase is None:
            raise _ProgressReportingError

        try:
            command = _attempt_progress.prepare_attempt_progress(
                execution_attempt_ref=self.execution_attempt_ref,
                phase=phase,
                condition_code=condition_code,
            )
        except _attempt_progress.AttemptProgressError:
            raise _ProgressReportingError

        if condition_code == self._state.last_attempted_condition_code:
            return

        await self._submit(command)

    async def _submit(self, command: _attempt_progress.PreparedAttemptProgress, /) -> None:
        # Preserve intended snapshot before I/O to suppress duplicate delivery if
        # retries become non-idempotent at the network boundary.
        self._state.last_attempted_phase = command.phase
        self._state.last_attempted_condition_code = command.condition_code

        delivery_failed = False
        try:
            delivery = await self.provider_client.report_attempt_progress(command)
        except Exception:
            delivery_failed = True
        if delivery_failed:
            raise _ProgressAdapterRaised

        if type(delivery) is bytes:
            try:
                confirmed_at = _attempt_progress.parse_attempt_progress_response(
                    delivery,
                    command=command,
                )
            except _attempt_progress.InvalidProgressResponse as error:
                reason = f"invalid_response:{error.reason}"
            except _attempt_progress.ProgressResponseDrift as error:
                reason = f"response_drift:{error.reason}"
            else:
                self.event_logging.emit(
                    _events.ProgressConfirmed(
                        provider_attempt_key=self.provider_attempt_key,
                        execution_attempt_ref=self.execution_attempt_ref,
                        phase=command.phase,
                        condition_code=command.condition_code,
                        updated_at=confirmed_at,
                    )
                )
                return
        elif type(delivery) is _provider_protocol.ExecutionAttemptUnavailable:
            reason = f"delivery_unavailable:{delivery.commit_certainty.value}"
        elif type(delivery) is _provider_protocol.ExecutionAttemptNotFound:
            reason = "attempt_not_found"
        elif type(delivery) is _provider_protocol.ExecutionAttemptConflict:
            reason = "attempt_conflict"
        elif type(delivery) is _provider_protocol.ProviderProtocolFailure:
            reason = (
                f"protocol:{delivery.reason.value}:{delivery.commit_certainty.value}"
            )
        else:
            raise _ProgressReportingError

        self.event_logging.emit(
            _events.ProgressUnconfirmed(
                bound_provider_attempt_key=self.provider_attempt_key,
                bound_execution_attempt_ref=self.execution_attempt_ref,
                phase=command.phase,
                delivery_condition_code=command.condition_code,
                reason=reason,
            )
        )


async def execute_analysis_until_available(
    request: _analysis.AnalysisRequest,
    /,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    analysis_kind_ref: str,
    execution_attempt_ref: str,
    provider_client: _provider_protocol.ProviderAttemptProgressClient,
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
    provider_client = _provider_protocol.require_provider_attempt_progress_client(
        provider_client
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
        provider_client=provider_client,
        analysis_processor=analysis_processor,
        report_availability=report_availability,
        wait_before_retry=wait_before_retry,
    )
    del request, event_logging, implementation_ref, analysis_kind_ref
    del execution_attempt_ref, provider_client, analysis_processor
    del report_availability, wait_before_retry
    try:
        return await operation
    except AnalysisExecutionError as error:
        reason = error.reason
    except Exception:
        reason = AnalysisExecutionFailureReason.UNEXPECTED_INTERNAL_EXCEPTION
    finally:
        del operation
    raise AnalysisExecutionError(reason) from None


async def _report_availability(
    callback: AnalysisAvailability,
    available: bool,
    /,
) -> bool:
    try:
        result = await callback(available)
    except asyncio.CancelledError:
        raise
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
    except asyncio.CancelledError:
        raise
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
    provider_client: _provider_protocol.ProviderAttemptProgressClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    report_availability: AnalysisAvailability,
    wait_before_retry: AnalysisRetryWait,
) -> AnalysisExecutionOutcome:
    progress = _BoundAttemptProgressReporter(
        provider_client=provider_client,
        event_logging=event_logging,
        provider_attempt_key=request.provider_attempt_key,
        execution_attempt_ref=execution_attempt_ref,
    )
    unavailability_kind: str | None = None
    retry_count = 0
    retry_started = False

    async def report_retry_condition_best_effort(
        condition_code: str | None,
    ) -> None:
        try:
            await progress.report_condition(condition_code)
        except _ProgressAdapterRaised:
            event_logging.emit(
                _events.ProgressUnconfirmed(
                    request_provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    retry_condition_code=condition_code,
                    reason="condition_delivery_exception",
                    implementation_ref=implementation_ref,
                    analysis_kind_ref=analysis_kind_ref,
                )
            )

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
        await report_retry_condition_best_effort(None)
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
            except asyncio.CancelledError:
                raise
            except _ProgressReportingError:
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
                await report_retry_condition_best_effort(unavailability_kind)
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
                await report_retry_condition_best_effort(unavailability_kind)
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
