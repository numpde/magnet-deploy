"""Own recovery of one durable terminal obligation before runtime activation.

This module does not own selected-Job admission, live terminal retention,
controller invocation, feed traversal, processor readiness, runtime
activation, or process cleanup and shutdown orchestration.
"""

from __future__ import annotations

import asyncio

import magnet_provider.analysis_lane_hold as _lane_hold
import magnet_provider.provider_events as _events
import magnet_provider.provider_pacing as _provider_pacing
import magnet_provider.run_outcome as _run_outcome
import magnet_provider.terminal_delivery as _terminal_delivery
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_status import (
    AnalysisLaneRecoveryStatusBoard,
    StatusPublishError,
    require_analysis_lane_recovery_status_board,
)
from magnet_provider.terminal_delivery import TerminalDeliveryProviderClient
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentRecoveryStore,
    TerminalIntentUnavailable,
    require_terminal_intent_recovery_store,
)


class _TerminalRecoveryCutoff(RuntimeError):
    pass


async def recover_retained_terminal_intent(
    *,
    identity: AnalysisImplementationIdentity,
    policy: AnalysisLanePolicy,
    terminal_intents: TerminalIntentRecoveryStore,
    provider_client: TerminalDeliveryProviderClient,
    status_board: AnalysisLaneRecoveryStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: _provider_pacing.ProviderPace,
) -> int | None:
    if type(identity) is not AnalysisImplementationIdentity:
        raise TypeError("analysis implementation identity is invalid")
    if type(policy) is not AnalysisLanePolicy:
        raise TypeError("analysis lane policy is invalid")
    terminal_intents = require_terminal_intent_recovery_store(terminal_intents)
    provider_client = _terminal_delivery.require_terminal_delivery_provider_client(
        provider_client
    )
    status_board = require_analysis_lane_recovery_status_board(status_board)
    if not isinstance(forced_shutdown, asyncio.Event):
        raise TypeError("forced shutdown event is invalid")
    pace = _provider_pacing.require_provider_pace(pace)
    poll_interval = policy.operational_poll_interval_seconds
    stop_event = status_board.stop_event
    if stop_event.is_set():
        return 0

    event_logging = ProviderEventLogging.load()
    reported_store_failure_phases: set[str] = set()
    terminal_redelivery_status_published = False

    def publish_terminal_redelivery_unready() -> None:
        nonlocal terminal_redelivery_status_published
        if terminal_redelivery_status_published:
            return
        status_board.set_terminal_redelivery(identity.implementation_ref, True)
        terminal_redelivery_status_published = True

    def report_store_unavailable(
        phase: str,
        error: TerminalIntentUnavailable,
    ) -> None:
        if phase not in reported_store_failure_phases:
            event_logging.emit(
                _events.TerminalIntentStoreUnavailable(
                    operation=error.operation,
                    reason=error.reason,
                )
            )
            reported_store_failure_phases.add(phase)
        publish_terminal_redelivery_unready()

    while True:
        try:
            claim_result = terminal_intents.acquire_runtime_ownership()
            if claim_result is not None:
                return _terminal_recovery_failed(
                    status_board,
                    event_logging=event_logging,
                    reason="terminal_intent_claim_result",
                )
            break
        except TerminalIntentUnavailable as error:
            report_store_unavailable("claim", error)
            if await _provider_pacing.call_provider_pace(
                pace,
                stop_event,
                poll_interval,
            ):
                return 0
        except TerminalIntentError as error:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"terminal_intent_{error.operation}_{error.reason}",
            )

    while True:
        try:
            loaded = terminal_intents.load()
            if loaded is not None and type(loaded) is not TerminalIntent:
                return _terminal_recovery_failed(
                    status_board,
                    event_logging=event_logging,
                    reason="terminal_intent_load_result",
                )
            intent: TerminalIntent | None = loaded
            break
        except TerminalIntentUnavailable as error:
            report_store_unavailable("load", error)
            if await _provider_pacing.call_provider_pace(
                pace,
                stop_event,
                poll_interval,
            ):
                return 0
        except TerminalIntentError as error:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"terminal_intent_{error.operation}_{error.reason}",
            )

    if reported_store_failure_phases:
        event_logging.emit(_events.TerminalIntentStoreRecovered())
    if intent is None:
        status_board.set_terminal_redelivery(identity.implementation_ref, False)
        return None
    if stop_event.is_set():
        return 0

    event_logging.emit(
        _events.TerminalIntentRecovered(
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
        )
    )
    publish_terminal_redelivery_unready()

    async def wait_after_durable_terminal_retry() -> bool:
        if await _provider_pacing.call_provider_pace(
            pace,
            None,
            poll_interval,
        ):
            raise _TerminalRecoveryCutoff
        return True

    async def wait_before_retirement_retry(
        store_unavailability: TerminalIntentUnavailable,
    ) -> bool:
        report_store_unavailable("retirement", store_unavailability)
        return await wait_after_durable_terminal_retry()

    try:
        outcome = await _terminal_delivery.deliver_retained_terminal_intent(
            intent,
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            provider_client=provider_client,
            prior_delivery_commit_possible=True,
            wait_before_redelivery=wait_after_durable_terminal_retry,
            wait_before_retirement_retry=wait_before_retirement_retry,
        )
    except _TerminalRecoveryCutoff:
        return 1
    except _run_outcome.FatalRunError as error:
        if (
            forced_shutdown.is_set()
            and _terminal_delivery.terminal_intent_matches_replayable_reconciliation(
                intent,
                error.reconciliation,
                job_ref=intent.job_ref,
            )
        ):
            return 1
        if error.reconciliation is None:
            return _terminal_recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=error.reason,
            )
        return await _lane_hold.hold_analysis_lane(
            status_board,
            error.reconciliation,
            identity=identity,
            event_logging=event_logging,
        )

    if type(outcome) in (
        _run_outcome.CompleteReconciliationNeeded,
        _run_outcome.FailReconciliationNeeded,
    ):
        return await _lane_hold.hold_analysis_lane(
            status_board,
            outcome,
            identity=identity,
            event_logging=event_logging,
        )
    if not _run_outcome.is_authoritative_terminal_outcome(outcome):
        raise _run_outcome.FatalRunError("terminal_intent_recovery_outcome")
    event_logging.emit(
        _events.TerminalIntentRetired(
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
        )
    )
    status_board.set_terminal_redelivery(identity.implementation_ref, False)
    return None


def _terminal_recovery_failed(
    status_board: AnalysisLaneRecoveryStatusBoard,
    *,
    event_logging: ProviderEventLogging,
    reason: str,
) -> int:
    event_logging.emit(_events.FatalRun(reason=reason))
    try:
        status_board.publish_fatal()
    except StatusPublishError:
        event_logging.emit(_events.StatusPublishFailed())
    return 1
