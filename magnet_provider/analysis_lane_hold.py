"""Own process-side hold projection and its stop-wait campaign."""

from __future__ import annotations

from typing import TypeAlias

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
import magnet_provider.job_feed as _job_feed
from magnet_provider.provider_status import (
    AnalysisLaneHoldStatusBoard,
    ProviderHoldStatus,
    require_analysis_lane_hold_status_board,
)
import magnet_provider.run_outcome as _run_outcome


AnalysisLaneHoldOutcome: TypeAlias = (
    _job_feed.JobFeedPageBudgetReached
    | _run_outcome.ExistingInProgress
    | _run_outcome.StartConflict
    | _run_outcome.ReconciliationEvidence
)


def report_analysis_lane_hold(
    outcome: AnalysisLaneHoldOutcome,
    /,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> ProviderHoldStatus:
    if type(identity) is not AnalysisImplementationIdentity:
        raise TypeError("analysis implementation identity is invalid")
    if type(event_logging) is not ProviderEventLogging:
        raise TypeError("provider event logging is invalid")
    if not _is_analysis_lane_hold_outcome(outcome):
        raise TypeError("analysis lane hold outcome is invalid")

    match outcome:
        case _job_feed.JobFeedPageBudgetReached(
            has_provider_execution_attempt=has_provider_execution_attempt
        ):
            event_logging.emit(
                _events.FeedCapacityReached(
                    has_provider_execution_attempt=has_provider_execution_attempt
                )
            )
            return ProviderHoldStatus.FEED_CAPACITY
        case _run_outcome.ExistingInProgress(start_receipt=receipt):
            event_logging.emit(
                _events.AttemptInProgress(
                    provider_attempt_key=receipt.provider_attempt_key,
                    execution_attempt_ref=receipt.execution_attempt_ref,
                    started_at=receipt.started_at,
                )
            )
            return ProviderHoldStatus.ATTEMPT_IN_PROGRESS
        case _run_outcome.StartConflict(provider_attempt_key=provider_attempt_key):
            event_logging.emit(
                _events.AttemptConflict(
                    provider_attempt_key=provider_attempt_key
                )
            )
            return ProviderHoldStatus.ATTEMPT_CONFLICT
        case _:
            event_logging.emit(_reconciliation_required_event(outcome, identity))
            return ProviderHoldStatus.RECONCILIATION


async def hold_analysis_lane(
    status_board: AnalysisLaneHoldStatusBoard,
    outcome: AnalysisLaneHoldOutcome,
    /,
    *,
    identity: AnalysisImplementationIdentity,
    event_logging: ProviderEventLogging,
) -> int:
    status_board = require_analysis_lane_hold_status_board(status_board)
    status = report_analysis_lane_hold(
        outcome,
        identity=identity,
        event_logging=event_logging,
    )
    status_board.set_hold(
        implementation_ref=identity.implementation_ref,
        status=status,
    )
    await status_board.stop_event.wait()
    return 1


def _is_analysis_lane_hold_outcome(value: object, /) -> bool:
    return type(value) in {
        _job_feed.JobFeedPageBudgetReached,
        _run_outcome.ExistingInProgress,
        _run_outcome.StartConflict,
    } or _run_outcome.is_reconciliation_evidence(value)


def _reconciliation_required_event(
    outcome: _run_outcome.ReconciliationEvidence,
    identity: AnalysisImplementationIdentity,
) -> _events.ReconciliationRequired:
    match outcome:
        case _run_outcome.StartReconciliationNeeded() if (
            type(outcome) is _run_outcome.StartReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="required",
                protocol_failure_reason=outcome.protocol_failure_reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.AnalysisReconciliationNeeded() if (
            type(outcome) is _run_outcome.AnalysisReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="analysis",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                reconciliation_reason=outcome.reason.value,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.CompleteReconciliationNeeded() if (
            type(outcome) is _run_outcome.CompleteReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="complete",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason.value,
                protocol_failure_reason=outcome.protocol_failure_reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.FailReconciliationNeeded() if (
            type(outcome) is _run_outcome.FailReconciliationNeeded
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="fail",
                reconciliation_evidence="required",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason.value,
                protocol_failure_reason=outcome.protocol_failure_reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.InvalidStartResponseEvidence() if (
            type(outcome) is _run_outcome.InvalidStartResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="invalid_response",
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.DriftingStartResponseEvidence() if (
            type(outcome) is _run_outcome.DriftingStartResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="start",
                reconciliation_evidence="drifting_response",
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.InvalidCompleteResponseEvidence() if (
            type(outcome) is _run_outcome.InvalidCompleteResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="complete",
                reconciliation_evidence="invalid_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.DriftingCompleteResponseEvidence() if (
            type(outcome) is _run_outcome.DriftingCompleteResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="complete",
                reconciliation_evidence="drifting_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.InvalidFailResponseEvidence() if (
            type(outcome) is _run_outcome.InvalidFailResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="fail",
                reconciliation_evidence="invalid_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _run_outcome.DriftingFailResponseEvidence() if (
            type(outcome) is _run_outcome.DriftingFailResponseEvidence
        ):
            return _events.ReconciliationRequired(
                provider_attempt_key=outcome.provider_attempt_key,
                reconciliation_stage="fail",
                reconciliation_evidence="drifting_response",
                execution_attempt_ref=outcome.execution_attempt_ref,
                terminal_command_sha256=outcome.terminal_command_sha256,
                reconciliation_reason=outcome.reason,
                implementation_ref=identity.implementation_ref,
                analysis_kind_ref=identity.analysis_kind_ref,
            )
        case _:
            raise _run_outcome.FatalRunError("unexpected_reconciliation_evidence")
