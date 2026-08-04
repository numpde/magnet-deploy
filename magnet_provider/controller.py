"""Own one selected Job's provider-API lifecycle without model semantics.

The controller orders input read, Attempt start, concurrent cancellation
observation and analysis, and the scientific terminal-command decision. The
process root supplies pacing and health publication; the injected processor
supplies analysis-specific interpretation and execution.
"""

from __future__ import annotations

import asyncio

import magnet_provider.analysis_contract as _analysis
import magnet_provider.attempt_observation as _attempt_observation
import magnet_provider.analysis_execution as _analysis_execution
import magnet_provider.job_feed as _job_feed
import magnet_provider.provider_events as _events
import magnet_provider.provider_protocol as _provider_protocol
import magnet_provider.run_outcome as _run_outcome
import magnet_provider.terminal_delivery as _terminal_delivery
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_identity import (
    provider_attempt_key as derive_provider_attempt_key,
)
from magnet_provider.attempt_outcome import (
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.attempt_start import (
    InvalidStartResponse,
    PreparedAttemptStart,
    StartDisposition,
    StartResponseDrift,
    parse_attempt_start_response,
    prepare_attempt_start,
)
from magnet_provider.job_input import JobInputError, parse_job_input_read_response
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.run_generation import (
    run_generation_admits,
    run_generation_fingerprint,
)
from magnet_provider.terminal_intent import TerminalIntentStore
_ANALYSIS_EXECUTION_FAILURE_PROJECTION = {
    _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE: (
        "progress_reporting_failure",
        _run_outcome.AnalysisReconciliationReason.PROGRESS_REPORTING_FAILURE,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.INVALID_OUTCOME_TYPE: (
        "analysis_outcome_type",
        _run_outcome.AnalysisReconciliationReason.INVALID_OUTCOME_TYPE,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.PROCESSOR_EXCEPTION: (
        "analysis_processor_exception",
        _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.AVAILABILITY_CALLBACK_EXCEPTION: (
        "analysis_processor_exception",
        _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.AVAILABILITY_CALLBACK_RESULT: (
        "analysis_processor_exception",
        _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.RETRY_CALLBACK_EXCEPTION: (
        "analysis_processor_exception",
        _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.RETRY_CALLBACK_RESULT: (
        "analysis_processor_exception",
        _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
    ),
    _analysis_execution.AnalysisExecutionFailureReason.UNEXPECTED_INTERNAL_EXCEPTION: (
        "analysis_processor_exception",
        _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
    ),
}
if set(_ANALYSIS_EXECUTION_FAILURE_PROJECTION) != set(
    _analysis_execution.AnalysisExecutionFailureReason
):
    raise RuntimeError("analysis execution failure projection is incomplete")


async def run_one(
    selection: _job_feed.SelectedJob,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    authority: _analysis.RunAuthority,
    provider_client: _provider_protocol.ProviderProtocolClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    terminal_intents: TerminalIntentStore,
    report_attempt_observation_availability: (
        _attempt_observation.AttemptObservationAvailability
    ),
    wait_before_attempt_observation: _attempt_observation.AttemptObservationWait,
    report_analysis_availability: _analysis_execution.AnalysisAvailability,
    wait_before_analysis_retry: _analysis_execution.AnalysisRetryWait,
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_retention_retry: (
        _terminal_delivery.TerminalIntentStoreRetryWait
    ),
    wait_before_terminal_redelivery: _terminal_delivery.TerminalRedeliveryWait,
    wait_before_terminal_retirement_retry: (
        _terminal_delivery.TerminalIntentStoreRetryWait
    ),
) -> _run_outcome.RunOneOutcome:
    """Run one Job while durably retaining any exact terminal obligation.

    Complete/fail unavailability admits paced redelivery while this process is
    live and across replacement. Start ambiguity remains reconciliation because
    it cannot authorize analysis takeover.
    """

    operation = _run_one_lifecycle(
        selection,
        event_logging=event_logging,
        implementation_ref=implementation_ref,
        authority=authority,
        provider_client=provider_client,
        analysis_processor=analysis_processor,
        terminal_intents=terminal_intents,
        report_attempt_observation_availability=(
            report_attempt_observation_availability
        ),
        wait_before_attempt_observation=wait_before_attempt_observation,
        report_analysis_availability=report_analysis_availability,
        wait_before_analysis_retry=wait_before_analysis_retry,
        maximum_cancellation_observation_gap_seconds=(
            maximum_cancellation_observation_gap_seconds
        ),
        wait_before_terminal_retention_retry=(
            wait_before_terminal_retention_retry
        ),
        wait_before_terminal_redelivery=wait_before_terminal_redelivery,
        wait_before_terminal_retirement_retry=(
            wait_before_terminal_retirement_retry
        ),
    )
    # The public frame is the durable exception boundary. Release all lifecycle
    # inputs before awaiting so a detached fatal error retains only its closed
    # reason and reconciliation evidence through this frame.
    del selection, event_logging, implementation_ref, authority
    del provider_client, analysis_processor, terminal_intents
    del report_attempt_observation_availability
    del wait_before_attempt_observation
    del report_analysis_availability, wait_before_analysis_retry
    del wait_before_terminal_retention_retry
    del wait_before_terminal_redelivery, wait_before_terminal_retirement_retry
    try:
        return await operation
    except _run_outcome.FatalRunError as error:
        fatal_error = error
    finally:
        del operation

    # The private lifecycle frame may have handled raw input, response, or
    # adapter exceptions. Its typed reconciliation is safe; its traceback and
    # incidental Python exception links are not part of that contract.
    fatal_error.__traceback__ = None
    fatal_error.__context__ = None
    fatal_error.__cause__ = None
    raise fatal_error from None


async def _run_one_lifecycle(
    selection: _job_feed.SelectedJob,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    authority: _analysis.RunAuthority,
    provider_client: _provider_protocol.ProviderProtocolClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    terminal_intents: TerminalIntentStore,
    report_attempt_observation_availability: (
        _attempt_observation.AttemptObservationAvailability
    ),
    wait_before_attempt_observation: _attempt_observation.AttemptObservationWait,
    report_analysis_availability: _analysis_execution.AnalysisAvailability,
    wait_before_analysis_retry: _analysis_execution.AnalysisRetryWait,
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_retention_retry: (
        _terminal_delivery.TerminalIntentStoreRetryWait
    ),
    wait_before_terminal_redelivery: _terminal_delivery.TerminalRedeliveryWait,
    wait_before_terminal_retirement_retry: (
        _terminal_delivery.TerminalIntentStoreRetryWait
    ),
) -> _run_outcome.RunOneOutcome:
    """Own the explicit sequential lifecycle inside one detachable frame."""

    if type(selection) is not _job_feed.SelectedJob:
        raise _run_outcome.FatalRunError("selection_type")
    if type(authority) is not _analysis.RunAuthority:
        raise _run_outcome.FatalRunError("authority_type")
    feed = selection.input_facts
    selected_analysis_kind = selection.analysis_kind_ref
    generation = authority.generation
    provider_ref = generation.provider_ref
    analysis_kind_ref = generation.analysis_kind_ref
    # This hash compresses the frozen generation for attempt identity; it is
    # not an independently configurable authority fact. Deriving it at the sole
    # consumer prevents composition from supplying two versions of one truth.
    generation_fingerprint = run_generation_fingerprint(generation)
    result_schema_id = authority.result_schema_id
    maximum_result_bytes = authority.maximum_result_bytes
    failure_policy = authority.failure_policy
    if not run_generation_admits(generation, created_at=selection.created_at):
        return _run_outcome.SelectionNotAdmitted()
    if selected_analysis_kind != analysis_kind_ref:
        return _run_outcome.SelectionNotAdmitted()

    processor_analysis_kind_ref = analysis_processor.analysis_kind_ref
    if not is_analysis_kind_ref(processor_analysis_kind_ref):
        raise _run_outcome.FatalRunError("processor_analysis_kind_ref")
    if processor_analysis_kind_ref != analysis_kind_ref:
        raise _run_outcome.FatalRunError("processor_analysis_kind_mismatch")
    provider_attempt_key = derive_provider_attempt_key(
        provider_ref=provider_ref,
        run_generation_fingerprint=generation_fingerprint,
        job_ref=feed.job_ref,
        input_fingerprint=feed.input_fingerprint,
    )
    try:
        input_read_outcome = await provider_client.read_job_input(
            job_ref=feed.job_ref,
            analysis_kind_ref=analysis_kind_ref,
        )
    except Exception:
        raise _run_outcome.FatalRunError("provider_input_delivery_exception") from None
    if type(input_read_outcome) is _provider_protocol.ProviderProtocolFailure:
        raise _run_outcome.FatalRunError(
            f"provider_input_delivery:{input_read_outcome.reason.value}"
        ) from None
    if type(input_read_outcome) is _provider_protocol.JobInputReadUnavailable:
        return _run_outcome.InputReadUnavailable()
    if type(input_read_outcome) is _provider_protocol.ProviderJobNotFound:
        return _run_outcome.StaleSelection()
    try:
        job_input = parse_job_input_read_response(input_read_outcome, feed=feed)
    except JobInputError as exc:
        raise _run_outcome.FatalRunError(
            f"invalid_job_input_response:{exc.reason}"
        ) from None

    try:
        processor_ready = await analysis_processor.ensure_ready()
    except Exception:
        raise _run_outcome.FatalRunError(
            "analysis_processor_readiness_exception"
        ) from None
    # Readiness is the last reversible gate before the start mutation. Keep it
    # inside the lifecycle owner so no caller can attach too early or begin an
    # attempt before its analysis implementation is available.
    if type(processor_ready) is not bool:
        raise _run_outcome.FatalRunError("analysis_processor_readiness_result")
    if not processor_ready:
        return _run_outcome.AnalysisProcessorUnavailable()

    start_command = prepare_attempt_start(
        job_ref=feed.job_ref,
        provider_ref=provider_ref,
        provider_attempt_key=provider_attempt_key,
    )
    try:
        start_outcome = await provider_client.start_attempt(start_command)
    except Exception:
        raise _run_outcome.FatalRunError(
            "provider_start_delivery_exception",
            reconciliation=_run_outcome.StartReconciliationNeeded(provider_attempt_key),
        ) from None
    if type(start_outcome) is _provider_protocol.ProviderProtocolFailure:
        start_reconciliation = None
        if (
            start_outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            start_reconciliation = _run_outcome.StartReconciliationNeeded(
                provider_attempt_key,
                protocol_failure_reason=start_outcome.reason,
            )
        raise _run_outcome.FatalRunError(
            f"provider_start_delivery:{start_outcome.reason.value}",
            reconciliation=start_reconciliation,
        ) from None
    if type(start_outcome) is _provider_protocol.ExecutionAttemptUnavailable:
        if (
            start_outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            return _run_outcome.StartReconciliationNeeded(provider_attempt_key)
        return _run_outcome.StartNotDelivered()
    if type(start_outcome) is _provider_protocol.ProviderJobNotFound:
        return _run_outcome.StaleSelection()
    if type(start_outcome) is _provider_protocol.ExecutionAttemptConflict:
        return _run_outcome.StartConflict(provider_attempt_key)
    try:
        start_receipt = parse_attempt_start_response(
            start_outcome,
            command=start_command,
            expected_analysis_kind_ref=analysis_kind_ref,
        )
    except InvalidStartResponse as exc:
        raise _run_outcome.FatalRunError(
            f"invalid_start_response:{exc.reason}",
            reconciliation=_run_outcome.InvalidStartResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=provider_attempt_key,
            ),
        ) from None
    except StartResponseDrift as exc:
        raise _run_outcome.FatalRunError(
            f"drifting_start_response:{exc.reason}",
            reconciliation=_run_outcome.DriftingStartResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=provider_attempt_key,
            ),
        ) from None
    if start_receipt.disposition is StartDisposition.REPLAYED_IN_PROGRESS:
        return _run_outcome.ExistingInProgress(start_receipt)
    if start_receipt.disposition is not StartDisposition.FRESH_IN_PROGRESS:
        return _run_outcome.ExistingTerminal(start_receipt)

    execution_attempt_ref = start_receipt.execution_attempt_ref
    event_logging.emit(
        _events.AttemptStarted(
            job_ref=feed.job_ref,
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            started_at=start_receipt.started_at,
        )
    )

    request = _analysis.AnalysisRequest(
        provider_attempt_key=provider_attempt_key,
        job_input=job_input,
    )

    def analysis_reconciliation(
        reason: _run_outcome.AnalysisReconciliationReason,
    ) -> _run_outcome.AnalysisReconciliationNeeded:
        return _run_outcome.AnalysisReconciliationNeeded(
            reason=reason,
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
        )

    try:
        # Attempt identity and its effects exist only after fresh admission.
        # Server A is the Job-cancellation authority, so its observation races
        # the opaque processor without entering the model-specific interface.
        outcome = await _race_analysis_with_attempt_observation(
            request,
            event_logging=event_logging,
            implementation_ref=implementation_ref,
            analysis_kind_ref=analysis_kind_ref,
            job_ref=feed.job_ref,
            execution_attempt_ref=execution_attempt_ref,
            provider_client=provider_client,
            analysis_processor=analysis_processor,
            report_observation_availability=(
                report_attempt_observation_availability
            ),
            wait_before_observation=wait_before_attempt_observation,
            report_analysis_availability=report_analysis_availability,
            wait_before_analysis_retry=wait_before_analysis_retry,
            maximum_observation_gap_seconds=(
                maximum_cancellation_observation_gap_seconds
            ),
        )
    except _attempt_observation.AttemptObservationError as exc:
        reason = _run_outcome.AnalysisReconciliationReason.ATTEMPT_OBSERVATION_FAILED
        # Keep cause and effect distinct: this event gives operators the safe,
        # closed observation cause; the process root separately publishes the
        # resulting reconciliation hold.
        event_logging.emit(
            _events.AttemptObservationFailed(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                reason=exc.reason,
            )
        )
        raise _run_outcome.FatalRunError(
            f"{reason.value}:{exc.reason}",
            reconciliation=analysis_reconciliation(reason),
        ) from None
    except _analysis_execution.AnalysisExecutionError as error:
        failure, reason = _ANALYSIS_EXECUTION_FAILURE_PROJECTION[error.reason]
        raise _run_outcome.FatalRunError(
            failure,
            reconciliation=analysis_reconciliation(reason),
        ) from None

    if type(outcome) is _attempt_observation.JobCancellationObserved:
        return _run_outcome.JobCancelled(
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
        )
    if type(outcome) is _analysis.AnalysisUnavailable:
        reason = (
            _run_outcome.AnalysisReconciliationReason
            .UNAVAILABILITY_ESCAPED_RETRY_BOUNDARY
        )
        event_logging.emit(
            _events.AnalysisRetryBoundaryViolation(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                kind=outcome.kind,
                implementation_ref=implementation_ref,
                analysis_kind_ref=analysis_kind_ref,
            )
        )
        raise _run_outcome.FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        )
    if type(outcome) is _analysis.AnalysisIndeterminate:
        return analysis_reconciliation(
            _run_outcome.AnalysisReconciliationReason.INDETERMINATE
        )
    if type(outcome) is _analysis.AnalysisSucceeded:
        if outcome.result_schema_id != result_schema_id:
            reason = _run_outcome.AnalysisReconciliationReason.RESULT_SCHEMA_NOT_ALLOWED
            raise _run_outcome.FatalRunError(
                reason.value,
                reconciliation=analysis_reconciliation(reason),
            )
        if len(outcome.canonical_result) > maximum_result_bytes:
            reason = _run_outcome.AnalysisReconciliationReason.RESULT_TOO_LARGE
            raise _run_outcome.FatalRunError(
                reason.value,
                reconciliation=analysis_reconciliation(reason),
            )

        # Authority already proved this schema/size pair fits the exact
        # envelope. Rejection here is an internal invariant failure, not a
        # processor result that can honestly be projected as a run outcome.
        complete_command = prepare_attempt_complete(
            execution_attempt_ref=execution_attempt_ref,
            result_schema_id=outcome.result_schema_id,
            canonical_result=outcome.canonical_result,
        )
        return await _terminal_delivery.retain_and_deliver_terminal_command(
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            provider_attempt_key=provider_attempt_key,
            job_ref=feed.job_ref,
            command=complete_command,
            provider_client=provider_client,
            wait_before_retention_retry=wait_before_terminal_retention_retry,
            wait_before_redelivery=wait_before_terminal_redelivery,
            wait_before_retirement_retry=(
                wait_before_terminal_retirement_retry
            ),
        )

    if type(outcome) is not _analysis.ClassifiedAnalysisFailure:
        reason = _run_outcome.AnalysisReconciliationReason.INVALID_OUTCOME_TYPE
        raise _run_outcome.FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        )
    failure_kind = outcome.kind
    try:
        resolved_failure = failure_policy.resolve(outcome)
    except _analysis.AnalysisContractError as error:
        event_logging.emit(
            _events.AnalysisFailurePolicyDrift(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                failure_kind=failure_kind,
                reason=error.reason,
            )
        )
        del outcome
        reason = _run_outcome.AnalysisReconciliationReason.FAILURE_POLICY_DRIFT
        raise _run_outcome.FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    if resolved_failure is None:
        del outcome
        event_logging.emit(
            _events.AnalysisFailureHeld(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                failure_kind=failure_kind,
            )
        )
        return analysis_reconciliation(
            _run_outcome.AnalysisReconciliationReason.FAILURE_HELD
        )

    fail_command = prepare_attempt_fail(
        execution_attempt_ref=execution_attempt_ref,
        failure_code=resolved_failure.failure_code,
        failure_message=resolved_failure.failure_message,
    )
    # The prepared command now owns the exact terminal bytes. Drop the semantic
    # carrier before I/O so detached delivery failures retain one representation.
    del outcome, resolved_failure
    return await _terminal_delivery.retain_and_deliver_terminal_command(
        event_logging=event_logging,
        terminal_intents=terminal_intents,
        provider_attempt_key=provider_attempt_key,
        job_ref=feed.job_ref,
        command=fail_command,
        provider_client=provider_client,
        wait_before_retention_retry=wait_before_terminal_retention_retry,
        wait_before_redelivery=wait_before_terminal_redelivery,
        wait_before_retirement_retry=wait_before_terminal_retirement_retry,
    )
async def _race_analysis_with_attempt_observation(
    request: _analysis.AnalysisRequest,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    analysis_kind_ref: str,
    job_ref: str,
    execution_attempt_ref: str,
    provider_client: _provider_protocol.ProviderProtocolClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    report_observation_availability: (
        _attempt_observation.AttemptObservationAvailability
    ),
    wait_before_observation: _attempt_observation.AttemptObservationWait,
    report_analysis_availability: _analysis_execution.AnalysisAvailability,
    wait_before_analysis_retry: _analysis_execution.AnalysisRetryWait,
    maximum_observation_gap_seconds: float,
) -> _analysis_execution.AnalysisExecutionOutcome | _attempt_observation.JobCancellationObserved:
    """Race one immutable analysis task against authoritative cancellation."""

    observation = await _attempt_observation.begin_attempt_observation(
        provider_client=provider_client,
        execution_attempt_ref=execution_attempt_ref,
        job_ref=job_ref,
        report_availability=report_observation_availability,
        wait_before_observation=wait_before_observation,
        maximum_observation_gap_seconds=maximum_observation_gap_seconds,
    )
    if type(observation) is _attempt_observation.JobCancellationObserved:
        return observation
    if type(observation) is _attempt_observation.AttemptTerminalObserved:
        raise _attempt_observation.AttemptObservationError(
            observation.failure_reason
        )
    if type(observation) is not _attempt_observation.RunningAttemptObservation:
        raise _attempt_observation.AttemptObservationError("observer_result")

    analysis = asyncio.create_task(
        _analysis_execution.execute_analysis_until_available(
            request,
            event_logging=event_logging,
            implementation_ref=implementation_ref,
            analysis_kind_ref=analysis_kind_ref,
            execution_attempt_ref=execution_attempt_ref,
            provider_client=provider_client,
            analysis_processor=analysis_processor,
            report_availability=report_analysis_availability,
            wait_before_retry=wait_before_analysis_retry,
        ),
        name="provider-analysis",
    )
    try:
        done, _ = await asyncio.wait(
            {analysis, observation.completion},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if observation.completion in done:
            analysis_was_running = not analysis.done()
            analysis.cancel()
            analysis_failed_to_stop, owner_cancelled = await _join_after_cancel(
                analysis,
                cancellation_requested=analysis_was_running,
            )
            if owner_cancelled:
                raise asyncio.CancelledError
            if analysis_failed_to_stop:
                raise _attempt_observation.AttemptObservationError(
                    "analysis_stop_failed"
                )
            observed = await observation.aclose()
            return _closed_observation_outcome(observed)

        observed = await observation.aclose()
        if observed is not None:
            return _closed_observation_outcome(observed)
        return analysis.result()
    except BaseException:
        analysis_was_running = not analysis.done()
        analysis.cancel()
        await _join_after_cancel(
            analysis,
            cancellation_requested=analysis_was_running,
        )
        try:
            await observation.aclose()
        except BaseException:
            pass
        raise


def _closed_observation_outcome(
    observation: _attempt_observation.ClosedAttemptObservation | None,
    /,
) -> _attempt_observation.JobCancellationObserved:
    if type(observation) is _attempt_observation.JobCancellationObserved:
        return observation
    if type(observation) is _attempt_observation.AttemptTerminalObserved:
        raise _attempt_observation.AttemptObservationError(
            observation.failure_reason
        )
    raise _attempt_observation.AttemptObservationError("observer_result")




async def _join_after_cancel(
    task: asyncio.Task[object],
    *,
    cancellation_requested: bool,
) -> tuple[bool, bool]:
    """Join one task and report failed stop separately from owner cancellation.

    The first returned flag means a requested cancellation did not stop the
    child cleanly. The second preserves cancellation concurrently delivered to
    the owner while it was still required to join the child.
    """

    owner = asyncio.current_task()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # shield surfaces both child and owner cancellation. Keep joining;
            # the owner state below distinguishes interruption without
            # abandoning the child's cleanup.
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
