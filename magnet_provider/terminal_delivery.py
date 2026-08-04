"""Own durable complete/fail command delivery, reconciliation, and retirement.

This module retains exact terminal commands, delivers and redelivers them,
accumulates commit uncertainty, parses authoritative receipts, constructs
terminal reconciliation evidence, and retires completed obligations. It does
not own Job admission, Attempt start, analysis execution, lane health, startup
store discovery, or process shutdown.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeAlias

import magnet_provider.attempt_observation as _attempt_observation
import magnet_provider.provider_events as _events
import magnet_provider.provider_protocol as _provider_protocol
import magnet_provider.run_outcome as _run_outcome
from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    CompleteResponseDrift,
    FailResponseDrift,
    InvalidCompleteResponse,
    InvalidFailResponse,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    parse_attempt_complete_response,
    parse_attempt_fail_response,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.terminal_intent import (
    TerminalCommand,
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentStore,
    TerminalIntentUnavailable,
    terminal_command_sha256,
)


TerminalIntentStoreRetryWait: TypeAlias = Callable[
    [TerminalIntentUnavailable], Awaitable[bool]
]
TerminalRedeliveryWait: TypeAlias = Callable[[], Awaitable[bool]]


_TerminalDeliveryCall: TypeAlias = Callable[
    [], Awaitable[_provider_protocol.TerminalDeliveryOutcome]
]


class _TerminalAdapterRaised(RuntimeError):
    """The provider adapter raised while an exact terminal command was sent."""


def _terminal_delivery_reconciliation_reason(
    outcome: (
        _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ),
    *,
    cumulative_commit_possible: bool,
) -> _run_outcome.TerminalReconciliationReason:
    """Classify terminal evidence without downgrading earlier ambiguity."""

    if type(outcome) in (
        _provider_protocol.ExecutionAttemptUnavailable,
        _provider_protocol.ProviderProtocolFailure,
    ):
        return (
            _run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            if cumulative_commit_possible
            or outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            else _run_outcome.TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
        )
    if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
        # Exact prior commitment would replay. These authoritative stored-state
        # answers therefore resolve, rather than downgrade, transport ambiguity.
        return _run_outcome.TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
    if type(outcome) is _provider_protocol.ExecutionAttemptConflict:
        return _run_outcome.TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT
    raise AssertionError("terminal delivery fact type was not closed")


async def _deliver_terminal(
    deliver: _TerminalDeliveryCall,
    *,
    prior_commit_possible: bool,
    wait_before_redelivery: TerminalRedeliveryWait,
) -> tuple[_provider_protocol.TerminalDeliveryOutcome, bool]:
    """Pace exact redelivery while retaining cumulative commit uncertainty."""

    commit_possible = prior_commit_possible
    while True:
        try:
            outcome = await deliver()
        except Exception:
            # Keep adapter failures distinct from failures in process-owned
            # pacing or status publication; only the former is delivery-ambiguous.
            raise _TerminalAdapterRaised from None
        if (
            type(outcome)
            in {
                _provider_protocol.ExecutionAttemptUnavailable,
                _provider_protocol.ProviderProtocolFailure,
            }
            and outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            commit_possible = True
        if type(outcome) is not _provider_protocol.ExecutionAttemptUnavailable:
            return outcome, commit_possible
        if not await wait_before_redelivery():
            return outcome, commit_possible


async def _deliver_terminal_intent(
    intent: TerminalIntent,
    *,
    event_logging: ProviderEventLogging,
    provider_client: _provider_protocol.ProviderProtocolClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: TerminalRedeliveryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Deliver one retained command and classify only command-bound evidence."""

    if type(intent) is not TerminalIntent:
        raise _run_outcome.FatalRunError("terminal_intent_type")
    command = intent.command
    provider_attempt_key = intent.provider_attempt_key
    execution_attempt_ref = command.execution_attempt_ref
    command_sha256 = terminal_command_sha256(command)
    if type(command) is PreparedAttemptComplete:
        try:
            outcome, commit_possible = await _deliver_terminal(
                lambda: provider_client.complete_attempt(command),
                prior_commit_possible=prior_delivery_commit_possible,
                wait_before_redelivery=wait_before_redelivery,
            )
        except _TerminalAdapterRaised:
            raise _run_outcome.FatalRunError(
                "provider_complete_delivery_exception",
                reconciliation=_run_outcome.CompleteReconciliationNeeded(
                    reason=(
                        _run_outcome.TerminalReconciliationReason
                        .DELIVERY_COMMIT_POSSIBLE
                    ),
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        if type(outcome) is _provider_protocol.ProviderProtocolFailure:
            reconciliation = _run_outcome.CompleteReconciliationNeeded(
                reason=_terminal_delivery_reconciliation_reason(
                    outcome,
                    cumulative_commit_possible=commit_possible,
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
                protocol_failure_reason=outcome.reason,
            )
            raise _run_outcome.FatalRunError(
                f"provider_complete_delivery:{outcome.reason.value}",
                reconciliation=reconciliation,
            ) from None
        if type(outcome) in (
            _provider_protocol.ExecutionAttemptUnavailable,
            _provider_protocol.ExecutionAttemptNotFound,
            _provider_protocol.ExecutionAttemptConflict,
        ):
            cancellation = None
            if type(outcome) is _provider_protocol.ExecutionAttemptConflict:
                try:
                    cancellation = await (
                        _attempt_observation
                        .resolve_completion_conflict_as_job_cancellation(
                            provider_client=provider_client,
                            execution_attempt_ref=execution_attempt_ref,
                            job_ref=intent.job_ref,
                        )
                    )
                except _attempt_observation.AttemptObservationError:
                    cancellation = None
            if type(cancellation) is _attempt_observation.JobCancellationObserved:
                return _run_outcome.JobCancelled(
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                )
            return _run_outcome.CompleteReconciliationNeeded(
                reason=_terminal_delivery_reconciliation_reason(
                    outcome,
                    cumulative_commit_possible=commit_possible,
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            )
        try:
            receipt = parse_attempt_complete_response(outcome, command=command)
        except InvalidCompleteResponse as exc:
            raise _run_outcome.FatalRunError(
                f"invalid_complete_response:{exc.reason}",
                reconciliation=_run_outcome.InvalidCompleteResponseEvidence(
                    reason=exc.reason,
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        except CompleteResponseDrift as exc:
            raise _run_outcome.FatalRunError(
                f"drifting_complete_response:{exc.reason}",
                reconciliation=_run_outcome.DriftingCompleteResponseEvidence(
                    reason=exc.reason,
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        event_logging.emit(
            _events.AttemptCompleted(
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=receipt.execution_attempt_ref,
                analysis_result_ref=receipt.analysis_result_ref,
                committed_at=receipt.committed_at,
                replayed=receipt.replayed,
            )
        )
        return receipt

    if type(command) is not PreparedAttemptFail:
        raise _run_outcome.FatalRunError("terminal_intent_command_type")
    try:
        outcome, commit_possible = await _deliver_terminal(
            lambda: provider_client.fail_attempt(command),
            prior_commit_possible=prior_delivery_commit_possible,
            wait_before_redelivery=wait_before_redelivery,
        )
    except _TerminalAdapterRaised:
        raise _run_outcome.FatalRunError(
            "provider_fail_delivery_exception",
            reconciliation=_run_outcome.FailReconciliationNeeded(
                reason=(
                    _run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    if type(outcome) is _provider_protocol.ProviderProtocolFailure:
        reconciliation = _run_outcome.FailReconciliationNeeded(
            reason=_terminal_delivery_reconciliation_reason(
                outcome,
                cumulative_commit_possible=commit_possible,
            ),
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=command_sha256,
            protocol_failure_reason=outcome.reason,
        )
        raise _run_outcome.FatalRunError(
            f"provider_fail_delivery:{outcome.reason.value}",
            reconciliation=reconciliation,
        ) from None
    if type(outcome) in (
        _provider_protocol.ExecutionAttemptUnavailable,
        _provider_protocol.ExecutionAttemptNotFound,
        _provider_protocol.ExecutionAttemptConflict,
    ):
        return _run_outcome.FailReconciliationNeeded(
            reason=_terminal_delivery_reconciliation_reason(
                outcome,
                cumulative_commit_possible=commit_possible,
            ),
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=command_sha256,
        )
    try:
        receipt = parse_attempt_fail_response(outcome, command=command)
    except InvalidFailResponse as exc:
        raise _run_outcome.FatalRunError(
            f"invalid_fail_response:{exc.reason}",
            reconciliation=_run_outcome.InvalidFailResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    except FailResponseDrift as exc:
        raise _run_outcome.FatalRunError(
            f"drifting_fail_response:{exc.reason}",
            reconciliation=_run_outcome.DriftingFailResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    event_logging.emit(
        _events.AttemptFailed(
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=receipt.execution_attempt_ref,
            failure_code=command.failure_code,
            committed_at=receipt.committed_at,
            replayed=receipt.replayed,
        )
    )
    return receipt


async def deliver_retained_terminal_intent(
    intent: TerminalIntent,
    /,
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentStore,
    provider_client: _provider_protocol.ProviderProtocolClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: TerminalRedeliveryWait,
    wait_before_retirement_retry: TerminalIntentStoreRetryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Deliver and retire one existing exact terminal obligation."""

    outcome = await _deliver_terminal_intent(
        intent,
        event_logging=event_logging,
        provider_client=provider_client,
        prior_delivery_commit_possible=prior_delivery_commit_possible,
        wait_before_redelivery=wait_before_redelivery,
    )
    if type(outcome) not in (
        AttemptCompleteReceipt,
        AttemptFailReceipt,
        _run_outcome.JobCancelled,
    ):
        return outcome
    while True:
        try:
            terminal_intents.clear(intent)
            return outcome
        except TerminalIntentUnavailable as error:
            if await wait_before_retirement_retry(error):
                continue
            raise _run_outcome.FatalRunError(
                f"terminal_intent_retirement_{error.reason}"
            ) from None
        except TerminalIntentError as error:
            _report_terminal_store_failure(error, event_logging=event_logging)
            raise _run_outcome.FatalRunError(
                f"terminal_intent_retirement_{error.reason}"
            ) from None


async def retain_and_deliver_terminal_command(
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentStore,
    provider_attempt_key: str,
    job_ref: str,
    command: TerminalCommand,
    provider_client: _provider_protocol.ProviderProtocolClient,
    wait_before_retention_retry: TerminalIntentStoreRetryWait,
    wait_before_redelivery: TerminalRedeliveryWait,
    wait_before_retirement_retry: TerminalIntentStoreRetryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Retain an exact complete/fail command before its first delivery."""

    while True:
        try:
            intent = terminal_intents.retain(
                provider_attempt_key=provider_attempt_key,
                job_ref=job_ref,
                command=command,
            )
            break
        except TerminalIntentUnavailable as error:
            if await wait_before_retention_retry(error):
                continue
            raise _run_outcome.FatalRunError(
                f"terminal_intent_retention_{error.reason}",
                reconciliation=_terminal_reconciliation_for_command(
                    command,
                    provider_attempt_key=provider_attempt_key,
                    reason=(
                        _run_outcome.TerminalReconciliationReason
                        .DELIVERY_PROVEN_NOT_COMMITTED
                    ),
                ),
            ) from None
        except TerminalIntentError as error:
            _report_terminal_store_failure(error, event_logging=event_logging)
            raise _run_outcome.FatalRunError(
                f"terminal_intent_retention_{error.reason}",
                reconciliation=_terminal_reconciliation_for_command(
                    command,
                    provider_attempt_key=provider_attempt_key,
                    reason=(
                        _run_outcome.TerminalReconciliationReason
                        .DELIVERY_PROVEN_NOT_COMMITTED
                    ),
                ),
            ) from None
    return await deliver_retained_terminal_intent(
        intent,
        event_logging=event_logging,
        terminal_intents=terminal_intents,
        provider_client=provider_client,
        prior_delivery_commit_possible=False,
        wait_before_redelivery=wait_before_redelivery,
        wait_before_retirement_retry=wait_before_retirement_retry,
    )


def _report_terminal_store_failure(
    error: TerminalIntentError,
    *,
    event_logging: ProviderEventLogging,
) -> None:
    event_logging.emit(
        _events.TerminalIntentStoreFailed(
            operation=error.operation,
            reason=error.reason,
        )
    )


def _terminal_reconciliation_for_command(
    command: TerminalCommand,
    *,
    provider_attempt_key: str,
    reason: _run_outcome.TerminalReconciliationReason,
) -> _run_outcome.CompleteReconciliationNeeded | _run_outcome.FailReconciliationNeeded:
    facts = {
        "reason": reason,
        "provider_attempt_key": provider_attempt_key,
        "execution_attempt_ref": command.execution_attempt_ref,
        "terminal_command_sha256": terminal_command_sha256(command),
    }
    match command:
        case PreparedAttemptComplete():
            return _run_outcome.CompleteReconciliationNeeded(**facts)
        case PreparedAttemptFail():
            return _run_outcome.FailReconciliationNeeded(**facts)
