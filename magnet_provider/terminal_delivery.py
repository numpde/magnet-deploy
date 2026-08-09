"""Own durable complete/fail command delivery, reconciliation, and retirement.

This module retains exact terminal commands, delivers and redelivers them,
accumulates commit uncertainty, parses authoritative receipts, constructs
terminal reconciliation evidence, and retires completed obligations. It does
not own Job admission, Attempt start, analysis execution, lane health, startup
store discovery, or process shutdown.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol, TypeAlias, cast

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
    TerminalIntentRetirementStore,
    TerminalIntentStore,
    TerminalIntentUnavailable,
    is_terminal_command,
    require_terminal_intent_retirement_store,
    require_terminal_intent_store,
    terminal_command_sha256,
)


TerminalIntentStoreRetryWait: TypeAlias = Callable[
    [TerminalIntentUnavailable], Awaitable[bool]
]
TerminalRedeliveryWait: TypeAlias = Callable[[], Awaitable[bool]]


class TerminalDeliveryProviderClient(
    _provider_protocol.ProviderTerminalMutationClient,
    Protocol,
):
    """Server A capabilities required by complete/fail terminal delivery."""


def require_terminal_delivery_provider_client(
    value: object,
    /,
) -> TerminalDeliveryProviderClient:
    _provider_protocol.require_provider_terminal_mutation_client(value)
    return cast(TerminalDeliveryProviderClient, value)


_TerminalDeliveryCall: TypeAlias = Callable[
    [], Awaitable[_provider_protocol.TerminalDeliveryOutcome]
]


class _TerminalAdapterRaised(RuntimeError):
    """The provider adapter raised while an exact terminal command was sent."""


class _InvalidRetryDecision(ValueError):
    """A retry controller returned a value outside its Boolean contract."""

    def __init__(
        self,
        reason: str,
        *,
        outcome: _provider_protocol.TerminalDeliveryOutcome | None = None,
        commit_possible: bool | None = None,
    ) -> None:
        self.reason = reason
        self.outcome = outcome
        self.commit_possible = commit_possible
        super().__init__(reason)


def _require_callable_callbacks(*callbacks: object) -> None:
    if any(not callable(callback) for callback in callbacks):
        raise ValueError("terminal delivery callbacks are invalid")


async def _retry_decision(
    callback: Callable[..., Awaitable[object]],
    *arguments: object,
    reason: str,
) -> bool:
    # Deliberately do not catch callback exceptions: the lane's cutoff control
    # exception must cross this boundary unchanged.
    result = await callback(*arguments)
    if type(result) is not bool:
        raise _InvalidRetryDecision(reason)
    return result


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
        try:
            retry = await _retry_decision(
                wait_before_redelivery,
                reason="terminal_redelivery_retry_result",
            )
        except _InvalidRetryDecision as error:
            raise _InvalidRetryDecision(
                error.reason,
                outcome=outcome,
                commit_possible=commit_possible,
            ) from None
        if not retry:
            return outcome, commit_possible


async def _deliver_terminal_intent(
    intent: TerminalIntent,
    *,
    event_logging: ProviderEventLogging,
    provider_client: TerminalDeliveryProviderClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: TerminalRedeliveryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Deliver one retained command and classify only command-bound evidence."""

    if type(intent) is not TerminalIntent:
        raise _run_outcome.FatalRunError("terminal_intent_type")
    if not is_terminal_command(intent.command):
        raise _run_outcome.FatalRunError("terminal_intent_command_type")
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
    terminal_intents: TerminalIntentRetirementStore,
    provider_client: TerminalDeliveryProviderClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: TerminalRedeliveryWait,
    wait_before_retirement_retry: TerminalIntentStoreRetryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Deliver and retire one existing exact terminal obligation."""

    if type(intent) is not TerminalIntent:
        raise _run_outcome.FatalRunError("terminal_intent_type")
    require_terminal_intent_retirement_store(terminal_intents)
    provider_client = require_terminal_delivery_provider_client(provider_client)
    if type(prior_delivery_commit_possible) is not bool:
        raise _run_outcome.FatalRunError(
            "terminal_delivery_prior_commit_possible_type"
        )
    _require_callable_callbacks(wait_before_redelivery, wait_before_retirement_retry)

    try:
        outcome = await _deliver_terminal_intent(
            intent,
            event_logging=event_logging,
            provider_client=provider_client,
            prior_delivery_commit_possible=prior_delivery_commit_possible,
            wait_before_redelivery=wait_before_redelivery,
        )
    except _InvalidRetryDecision as error:
        if (
            type(error.outcome)
            in (
                _provider_protocol.ExecutionAttemptUnavailable,
                _provider_protocol.ProviderProtocolFailure,
            )
            and error.commit_possible is not None
        ):
            reason = _terminal_delivery_reconciliation_reason(
                error.outcome,
                cumulative_commit_possible=error.commit_possible,
            )
        else:
            reason = _run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
        raise _run_outcome.FatalRunError(
            "terminal_redelivery_retry_result",
            reconciliation=_terminal_reconciliation_for_command(
                intent.command,
                provider_attempt_key=intent.provider_attempt_key,
                reason=reason,
            ),
        ) from None
    if not _run_outcome.is_authoritative_terminal_outcome(outcome):
        return outcome
    await retire_terminal_intent(
        intent,
        event_logging=event_logging,
        terminal_intents=terminal_intents,
        wait_before_retirement_retry=wait_before_retirement_retry,
    )
    return outcome


async def retire_terminal_intent(
    intent: TerminalIntent,
    /,
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentRetirementStore,
    wait_before_retirement_retry: TerminalIntentStoreRetryWait,
) -> None:
    """Retire one exact terminal obligation through the owned store loop."""

    if type(intent) is not TerminalIntent:
        raise _run_outcome.FatalRunError("terminal_intent_type")
    require_terminal_intent_retirement_store(terminal_intents)
    _require_callable_callbacks(wait_before_retirement_retry)
    while True:
        try:
            retirement_result = terminal_intents.clear(intent)
            if retirement_result is not None:
                raise _run_outcome.FatalRunError(
                    "terminal_intent_retirement_result"
                )
            return
        except TerminalIntentUnavailable as error:
            try:
                retry = await _retry_decision(
                    wait_before_retirement_retry,
                    error,
                    reason="terminal_intent_retirement_retry_result",
                )
            except _InvalidRetryDecision:
                raise _run_outcome.FatalRunError(
                    "terminal_intent_retirement_retry_result"
                ) from None
            if retry:
                continue
            raise _run_outcome.FatalRunError(
                f"terminal_intent_retirement_{error.reason}"
            ) from None
        except TerminalIntentError as error:
            _report_terminal_store_failure(error, event_logging=event_logging)
            raise _run_outcome.FatalRunError(
                f"terminal_intent_retirement_{error.reason}"
            ) from None


async def retain_terminal_command(
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentStore,
    provider_attempt_key: str,
    job_ref: str,
    command: TerminalCommand,
    wait_before_retention_retry: TerminalIntentStoreRetryWait,
) -> TerminalIntent:
    """Retain one exact complete/fail command before any provider mutation."""

    require_terminal_intent_store(terminal_intents)
    if not is_terminal_command(command):
        raise _run_outcome.FatalRunError("terminal_intent_command_type")
    _require_callable_callbacks(wait_before_retention_retry)

    while True:
        try:
            intent = terminal_intents.retain(
                provider_attempt_key=provider_attempt_key,
                job_ref=job_ref,
                command=command,
            )
            if (
                type(intent) is not TerminalIntent
                or intent.provider_attempt_key != provider_attempt_key
                or intent.job_ref != job_ref
                or not is_terminal_command(intent.command)
                or intent.command != command
            ):
                raise _run_outcome.FatalRunError(
                    "terminal_intent_retention_result",
                    reconciliation=_terminal_reconciliation_for_command(
                        command,
                        provider_attempt_key=provider_attempt_key,
                        reason=(
                            _run_outcome.TerminalReconciliationReason
                            .DELIVERY_PROVEN_NOT_COMMITTED
                        ),
                    ),
                ) from None
            return intent
        except TerminalIntentUnavailable as error:
            try:
                retry = await _retry_decision(
                    wait_before_retention_retry,
                    error,
                    reason="terminal_intent_retention_retry_result",
                )
            except _InvalidRetryDecision:
                raise _run_outcome.FatalRunError(
                    "terminal_intent_retention_retry_result",
                    reconciliation=_terminal_reconciliation_for_command(
                        command,
                        provider_attempt_key=provider_attempt_key,
                        reason=(
                            _run_outcome.TerminalReconciliationReason
                            .DELIVERY_PROVEN_NOT_COMMITTED
                        ),
                    ),
                ) from None
            if retry:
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


async def retain_and_deliver_terminal_command(
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentStore,
    provider_attempt_key: str,
    job_ref: str,
    command: TerminalCommand,
    provider_client: TerminalDeliveryProviderClient,
    wait_before_retention_retry: TerminalIntentStoreRetryWait,
    wait_before_redelivery: TerminalRedeliveryWait,
    wait_before_retirement_retry: TerminalIntentStoreRetryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Retain, deliver, and retire one exact complete/fail command."""

    require_terminal_intent_store(terminal_intents)
    provider_client = require_terminal_delivery_provider_client(provider_client)
    if not is_terminal_command(command):
        raise _run_outcome.FatalRunError("terminal_intent_command_type")
    _require_callable_callbacks(
        wait_before_retention_retry,
        wait_before_redelivery,
        wait_before_retirement_retry,
    )
    intent = await retain_terminal_command(
        event_logging=event_logging,
        terminal_intents=terminal_intents,
        provider_attempt_key=provider_attempt_key,
        job_ref=job_ref,
        command=command,
        wait_before_retention_retry=wait_before_retention_retry,
    )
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
    if not is_terminal_command(command):
        raise _run_outcome.FatalRunError("terminal_reconciliation_command_type")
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
    raise _run_outcome.FatalRunError("terminal_reconciliation_command_type")


def terminal_intent_matches_replayable_reconciliation(
    intent: TerminalIntent | None,
    evidence: _run_outcome.ReconciliationEvidence | None,
    /,
    *,
    job_ref: str,
) -> bool:
    """Prove one retained terminal command can replay this uncertainty."""

    if (
        type(intent) is not TerminalIntent
        or type(job_ref) is not str
        or intent.job_ref != job_ref
        or not _run_outcome.is_terminal_reconciliation_evidence(evidence)
        or not is_terminal_command(intent.command)
        or evidence.reason
        not in {
            _run_outcome.TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            _run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        }
        or evidence.protocol_failure_reason is not None
    ):
        return False
    expected = _terminal_reconciliation_for_command(
        intent.command,
        provider_attempt_key=intent.provider_attempt_key,
        reason=evidence.reason,
    )
    return type(expected) is type(evidence) and expected == evidence
