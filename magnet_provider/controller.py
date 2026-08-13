"""Own the complete selected-Job lifecycle without model semantics.

The analysis lane owns feed traversal and process-level fatal projection.  This
module owns everything after a ``SelectedJob`` enters the lane: pre-start
admission, Attempt mutation ordering, analysis/cancellation coordination,
terminal delivery, reconciliation/hold decisions, and post-terminal readiness.

``run_one`` remains the focused Attempt-transition seam used by phase-level
tests.  Production callers use ``run_selected_job`` and therefore see only the
lane-level disposition needed to continue feed orchestration. Rich Attempt
facts never cross back into the lane service.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import StrEnum

import magnet_provider.analysis_contract as _analysis
import magnet_provider.analysis_execution as _analysis_execution
import magnet_provider.analysis_lane_control as _lane_control
import magnet_provider.analysis_lane_hold as _lane_hold
import magnet_provider.analysis_processor_readiness as _processor_readiness
import magnet_provider.attempt_observation as _attempt_observation
import magnet_provider.job_feed as _job_feed
import magnet_provider.provider_events as _events
import magnet_provider.provider_attempt_recovery as _attempt_recovery
import magnet_provider.provider_protocol as _provider_protocol
import magnet_provider.run_outcome as _run_outcome
import magnet_provider.terminal_delivery as _terminal_delivery
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.analysis_lane import RunningAnalysisLane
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
from magnet_provider.provider_pacing import ProviderPace, call_provider_pace
from magnet_provider.provider_status import AnalysisLaneStatusBoard
from magnet_provider.run_generation import (
    run_generation_admits,
    run_generation_fingerprint,
)


class SelectedJobDisposition(StrEnum):
    """The only selected-Job facts that feed traversal is allowed to observe."""

    CONTINUE_CURRENT_TRAVERSAL = "continue_current_traversal"
    CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING = (
        "continue_current_traversal_with_feed_recovery_pending"
    )
    EXIT_SUCCESS = "exit_success"
    EXIT_FAILURE = "exit_failure"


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


async def run_selected_job(
    selection: _job_feed.SelectedJob,
    *,
    lane: RunningAnalysisLane,
    provider_client: _provider_protocol.ProviderProtocolClient,
    status_board: AnalysisLaneStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
    attempt_ownership: _attempt_recovery.ProviderAttemptOwnership,
) -> SelectedJobDisposition:
    """Own one selected Job and return only the next feed-level action.

    Attempt and reconciliation outcomes are intentionally consumed here.  The
    caller owns the feed, not the Attempt lifecycle, so exposing those outcomes
    would recreate a second state machine in ``analysis_lane_service``.
    """

    provider_attempt_key = _provider_attempt_key_for(selection, lane.authority)
    if not attempt_ownership.claim(provider_attempt_key):
        return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
    try:
        policy = lane.configured.policy
        identity = lane.identity
        stop_event = status_board.stop_event
        poll_interval = policy.operational_poll_interval_seconds

        # One selected Job is one observation of event-routing policy.  Every event
        # emitted while resolving this selection shares that snapshot, including
        # retries and any eventual hold.
        event_logging = ProviderEventLogging.load()
        control = _lane_control.SelectedJobControl(
            identity=identity,
            event_logging=event_logging,
            status_board=status_board,
            policy=policy,
            pace=pace,
        )
        while not stop_event.is_set():
            try:
                outcome = await run_one(
                    selection,
                    event_logging=event_logging,
                    implementation_ref=identity.implementation_ref,
                    authority=lane.authority,
                    provider_client=provider_client,
                    analysis_processor=lane.processor,
                    report_attempt_observation_availability=(
                        control.report_attempt_observation_availability
                    ),
                    wait_before_attempt_observation=(
                        control.wait_before_attempt_observation
                    ),
                    report_analysis_availability=(
                        control.report_analysis_availability
                    ),
                    wait_before_analysis_retry=control.wait_before_analysis_retry,
                    wait_before_start_retry=control.wait_before_start_redelivery,
                    maximum_cancellation_observation_gap_seconds=(
                        policy.maximum_cancellation_observation_gap_seconds
                    ),
                    wait_before_terminal_redelivery=(
                        control.wait_before_terminal_redelivery
                    ),
                )
            except _lane_control.TerminalRetryCutoff:
                return SelectedJobDisposition.EXIT_FAILURE
            except _run_outcome.FatalRunError as error:
                if (
                    forced_shutdown.is_set()
                    and _terminal_delivery.is_terminal_delivery_uncertainty(
                        error.reconciliation
                    )
                ):
                    return SelectedJobDisposition.EXIT_FAILURE
                if control.terminal_retry_error is not None:
                    if error.reconciliation is not None:
                        _lane_hold.report_analysis_lane_hold(
                            error.reconciliation,
                            identity=identity,
                            event_logging=event_logging,
                        )
                    raise control.terminal_retry_error
                if error.reconciliation is None:
                    raise
                if control.operation_control_error is not None:
                    _lane_hold.report_analysis_lane_hold(
                        error.reconciliation,
                        identity=identity,
                        event_logging=event_logging,
                    )
                    raise control.operation_control_error
                # Reconciliation evidence is already scrubbed of input and command
                # bytes.  Hold here, where the mutation history is still known,
                # rather than asking the feed owner to reconstruct its meaning.
                await _lane_hold.hold_analysis_lane(
                    status_board,
                    error.reconciliation,
                    identity=identity,
                    event_logging=event_logging,
                )
                return SelectedJobDisposition.EXIT_FAILURE

            if type(outcome) is _run_outcome.AttemptObservationGapExpired:
                stop_event.set()
                return SelectedJobDisposition.EXIT_SUCCESS

            if control.terminal_retry_error is not None:
                if not _run_outcome.is_terminal_reconciliation_evidence(outcome):
                    raise _run_outcome.FatalRunError("terminal_retry_outcome")
                _lane_hold.report_analysis_lane_hold(
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
                raise control.terminal_retry_error

            if control.operation_control_error is not None:
                if (
                    type(outcome)
                    in {
                        _run_outcome.StartReconciliationNeeded,
                        _run_outcome.AnalysisReconciliationNeeded,
                    }
                    or _run_outcome.is_terminal_reconciliation_evidence(outcome)
                ):
                    _lane_hold.report_analysis_lane_hold(
                        outcome,
                        identity=identity,
                        event_logging=event_logging,
                    )
                raise control.operation_control_error

            if _run_outcome.is_authoritative_terminal_outcome(outcome):
                if type(outcome) is _run_outcome.JobCancelled:
                    event_logging.emit(
                        _events.JobCancelled(
                            provider_attempt_key=outcome.provider_attempt_key,
                            execution_attempt_ref=outcome.execution_attempt_ref,
                        )
                    )
                elif type(outcome) is _run_outcome.AttemptExpired:
                    event_logging.emit(
                        _events.AttemptExpired(
                            provider_attempt_key=outcome.provider_attempt_key,
                            execution_attempt_ref=outcome.execution_attempt_ref,
                        )
                    )
                # A terminal transition may retire processor availability.  Clear
                # the old readiness fact before probing again; only the shared
                # readiness campaign may restore it.
                status_board.revalidate_processor_after_terminal(
                    identity.implementation_ref
                )
                if not await _processor_readiness.wait_for_processor_ready(
                    lane,
                    event_logging=event_logging,
                    starts_unavailable=False,
                    status_board=status_board,
                    pace=pace,
                ):
                    return SelectedJobDisposition.EXIT_SUCCESS
                return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL

            if _run_outcome.is_terminal_reconciliation_evidence(outcome):
                await _lane_hold.hold_analysis_lane(
                    status_board,
                    outcome,
                    identity=identity,
                    event_logging=event_logging,
                )
                return SelectedJobDisposition.EXIT_FAILURE

            match outcome:
                case _run_outcome.StaleSelection():
                    return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
                case _run_outcome.ExistingTerminal(start_receipt=receipt):
                    event_logging.emit(
                        _events.AttemptTerminalReplayed(
                            job_ref=selection.input_facts.job_ref,
                            provider_attempt_key=receipt.provider_attempt_key,
                            execution_attempt_ref=receipt.execution_attempt_ref,
                            disposition=receipt.disposition,
                            started_at=receipt.started_at,
                        )
                    )
                    return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
                case _run_outcome.SelectionNotAdmitted():
                    return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
                case _run_outcome.AnalysisProcessorUnavailable():
                    # ``run_one`` discards the decoded Job input before returning.
                    # After readiness recovers, the loop deliberately invokes it
                    # again from input read rather than retaining private input
                    # across an unbounded recovery wait.
                    if not await _processor_readiness.wait_for_processor_ready(
                        lane,
                        event_logging=event_logging,
                        starts_unavailable=True,
                        status_board=status_board,
                        pace=pace,
                    ):
                        return SelectedJobDisposition.EXIT_SUCCESS
                case (
                    _run_outcome.InputReadUnavailable()
                    | _run_outcome.StartNotDelivered()
                ):
                    event_logging.emit(_events.ServerAUnavailable())
                    status_board.set_feed_available(
                        identity.implementation_ref,
                        False,
                    )
                    if await call_provider_pace(pace, stop_event, poll_interval):
                        return SelectedJobDisposition.EXIT_SUCCESS
                    # Only a new feed response may restore readiness after this
                    # selected-Job path withdrew it and paced once.
                    return (
                        SelectedJobDisposition
                        .CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING
                    )
                case _run_outcome.ExistingInProgress():
                    return SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
                case _run_outcome.StartConflict():
                    await _lane_hold.hold_analysis_lane(
                        status_board,
                        outcome,
                        identity=identity,
                        event_logging=event_logging,
                    )
                    return SelectedJobDisposition.EXIT_FAILURE
                case (
                    _run_outcome.StartReconciliationNeeded()
                    | _run_outcome.AnalysisReconciliationNeeded()
                ):
                    await _lane_hold.hold_analysis_lane(
                        status_board,
                        outcome,
                        identity=identity,
                        event_logging=event_logging,
                    )
                    return SelectedJobDisposition.EXIT_FAILURE
                case _:
                    raise _run_outcome.FatalRunError("unexpected_run_outcome")

        return SelectedJobDisposition.EXIT_SUCCESS
    finally:
        attempt_ownership.release(provider_attempt_key)


def _provider_attempt_key_for(
    selection: _job_feed.SelectedJob,
    authority: _analysis.RunAuthority,
) -> str:
    generation = authority.generation
    return derive_provider_attempt_key(
        provider_ref=generation.provider_ref,
        run_generation_fingerprint=run_generation_fingerprint(generation),
        job_ref=selection.input_facts.job_ref,
        input_fingerprint=selection.input_facts.input_fingerprint,
    )


async def run_one(
    selection: _job_feed.SelectedJob,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    authority: _analysis.RunAuthority,
    provider_client: _provider_protocol.ProviderProtocolClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    report_attempt_observation_availability: (
        _attempt_observation.AttemptObservationAvailability
    ),
    wait_before_attempt_observation: _attempt_observation.AttemptObservationWait,
    report_analysis_availability: _analysis_execution.AnalysisAvailability,
    wait_before_analysis_retry: _analysis_execution.AnalysisRetryWait,
    wait_before_start_retry: Callable[[], Awaitable[bool]],
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_redelivery: _terminal_delivery.TerminalRedeliveryWait,
) -> _run_outcome.RunOneOutcome:
    """Advance one Job through the Attempt transition engine.

    This function intentionally does not decide feed traversal, lane holds, or
    process exit. Its rich result is consumed by ``run_selected_job`` in this
    same module.  Keeping it callable preserves focused tests of mutation order
    without making those results part of the production lane-service contract.
    """

    operation = _run_one_lifecycle(
        selection,
        event_logging=event_logging,
        implementation_ref=implementation_ref,
        authority=authority,
        provider_client=provider_client,
        analysis_processor=analysis_processor,
        report_attempt_observation_availability=(
            report_attempt_observation_availability
        ),
        wait_before_attempt_observation=wait_before_attempt_observation,
        report_analysis_availability=report_analysis_availability,
        wait_before_analysis_retry=wait_before_analysis_retry,
        wait_before_start_retry=wait_before_start_retry,
        maximum_cancellation_observation_gap_seconds=(
            maximum_cancellation_observation_gap_seconds
        ),
        wait_before_terminal_redelivery=wait_before_terminal_redelivery,
    )
    # The public frame is the durable exception boundary. Release all lifecycle
    # inputs before awaiting so a detached fatal error retains only its closed
    # reason and reconciliation evidence through this frame.
    del selection, event_logging, implementation_ref, authority
    del provider_client, analysis_processor
    del report_attempt_observation_availability
    del wait_before_attempt_observation
    del report_analysis_availability, wait_before_analysis_retry
    del wait_before_start_retry
    del wait_before_terminal_redelivery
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
    report_attempt_observation_availability: (
        _attempt_observation.AttemptObservationAvailability
    ),
    wait_before_attempt_observation: _attempt_observation.AttemptObservationWait,
    report_analysis_availability: _analysis_execution.AnalysisAvailability,
    wait_before_analysis_retry: _analysis_execution.AnalysisRetryWait,
    wait_before_start_retry: Callable[[], Awaitable[bool]],
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_redelivery: _terminal_delivery.TerminalRedeliveryWait,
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
    provider_attempt_key = _provider_attempt_key_for(selection, authority)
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
    start_delivery_uncertain = False
    while True:
        try:
            start_outcome = await provider_client.start_attempt(start_command)
        except Exception:
            raise _run_outcome.FatalRunError(
                "provider_start_delivery_exception",
                reconciliation=_run_outcome.StartReconciliationNeeded(
                    provider_attempt_key
                ),
            ) from None
        if type(start_outcome) is _provider_protocol.ProviderProtocolFailure:
            start_reconciliation = None
            if (
                start_delivery_uncertain
                or start_outcome.commit_certainty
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
        if type(start_outcome) is not _provider_protocol.ExecutionAttemptUnavailable:
            break
        if (
            not start_delivery_uncertain
            and start_outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
        ):
            return _run_outcome.StartNotDelivered()
        start_delivery_uncertain = True
        try:
            retry = await wait_before_start_retry()
        except Exception:
            raise _run_outcome.FatalRunError(
                "start_retry_callback_exception",
                reconciliation=_run_outcome.StartReconciliationNeeded(
                    provider_attempt_key
                ),
            ) from None
        if type(retry) is not bool:
            raise _run_outcome.FatalRunError(
                "start_retry_callback_result",
                reconciliation=_run_outcome.StartReconciliationNeeded(
                    provider_attempt_key
                ),
            )
        if not retry:
            return _run_outcome.StartReconciliationNeeded(provider_attempt_key)
    if type(start_outcome) is _provider_protocol.ProviderJobNotFound:
        if start_delivery_uncertain:
            return _run_outcome.StartReconciliationNeeded(provider_attempt_key)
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
        if not start_delivery_uncertain:
            return _run_outcome.ExistingInProgress(start_receipt)
    elif start_receipt.disposition is not StartDisposition.FRESH_IN_PROGRESS:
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
        event_logging.emit(
            _events.AttemptObservationFailed(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                reason=exc.reason,
            )
        )
        if exc.reason == "unavailable_too_long":
            return _run_outcome.AttemptObservationGapExpired()
        reason = (
            _run_outcome.AnalysisReconciliationReason.ATTEMPT_OBSERVATION_FAILED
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
    if type(outcome) is _attempt_observation.AttemptExpiredObserved:
        return _run_outcome.AttemptExpired(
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
        return await _deliver_terminal_command_with_conflict_confirmation(
            complete_command,
            event_logging=event_logging,
            provider_attempt_key=provider_attempt_key,
            job_ref=feed.job_ref,
            provider_client=provider_client,
            report_observation_availability=(
                report_attempt_observation_availability
            ),
            wait_before_observation=wait_before_attempt_observation,
            maximum_observation_gap_seconds=(
                maximum_cancellation_observation_gap_seconds
            ),
            wait_before_redelivery=wait_before_terminal_redelivery,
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
    return await _deliver_terminal_command_with_conflict_confirmation(
        fail_command,
        event_logging=event_logging,
        provider_attempt_key=provider_attempt_key,
        job_ref=feed.job_ref,
        provider_client=provider_client,
        report_observation_availability=(
            report_attempt_observation_availability
        ),
        wait_before_observation=wait_before_attempt_observation,
        maximum_observation_gap_seconds=(
            maximum_cancellation_observation_gap_seconds
        ),
        wait_before_redelivery=wait_before_terminal_redelivery,
    )


async def _deliver_terminal_command_with_conflict_confirmation(
    command: _terminal_delivery.TerminalCommand,
    *,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    job_ref: str,
    provider_client: _provider_protocol.ProviderProtocolClient,
    report_observation_availability: (
        _attempt_observation.AttemptObservationAvailability
    ),
    wait_before_observation: _attempt_observation.AttemptObservationWait,
    maximum_observation_gap_seconds: float,
    wait_before_redelivery: _terminal_delivery.TerminalRedeliveryWait,
) -> _run_outcome.TerminalCommandOutcome:
    outcome = await _terminal_delivery.deliver_terminal_command(
        command,
        event_logging=event_logging,
        provider_attempt_key=provider_attempt_key,
        provider_client=provider_client,
        wait_before_redelivery=wait_before_redelivery,
    )
    if (
        not _run_outcome.is_terminal_reconciliation_evidence(outcome)
        or outcome.reason
        is not _run_outcome.TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT
    ):
        return outcome

    try:
        observation = await _attempt_observation.begin_attempt_observation(
            provider_client=provider_client,
            execution_attempt_ref=command.execution_attempt_ref,
            job_ref=job_ref,
            report_availability=report_observation_availability,
            wait_before_observation=wait_before_observation,
            maximum_observation_gap_seconds=maximum_observation_gap_seconds,
        )
        if type(observation) is _attempt_observation.RunningAttemptObservation:
            observation = await observation.aclose()
    except _attempt_observation.AttemptObservationError as error:
        event_logging.emit(
            _events.AttemptObservationFailed(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=command.execution_attempt_ref,
                reason=error.reason,
            )
        )
        return outcome

    if type(observation) is _attempt_observation.AttemptExpiredObserved:
        return _run_outcome.AttemptExpired(
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=command.execution_attempt_ref,
        )
    return outcome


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
) -> (
    _analysis_execution.AnalysisExecutionOutcome
    | _attempt_observation.ClosedAttemptObservation
):
    """Race one immutable analysis task against authoritative Attempt closure."""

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
    if type(observation) is _attempt_observation.AttemptExpiredObserved:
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
        _, owner_cancelled = await _join_after_cancel(
            analysis,
            cancellation_requested=analysis_was_running,
        )
        try:
            await observation.aclose()
        except asyncio.CancelledError:
            owner_cancelled = True
        except BaseException:
            pass
        if owner_cancelled:
            raise asyncio.CancelledError
        raise


def _closed_observation_outcome(
    observation: _attempt_observation.ClosedAttemptObservation | None,
    /,
) -> (
    _attempt_observation.JobCancellationObserved
    | _attempt_observation.AttemptExpiredObserved
):
    if type(observation) is _attempt_observation.JobCancellationObserved:
        return observation
    if type(observation) is _attempt_observation.AttemptExpiredObserved:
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
            # shield surfaces both child and owner cancellation. Keep joining;
            # a still-running child or a new owner cancellation request
            # distinguishes owner interruption without abandoning cleanup.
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
