"""Own exact complete/fail delivery and command-bound reconciliation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from hashlib import sha256
from typing import Protocol, TypeAlias, TypeGuard, cast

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


TerminalCommand: TypeAlias = PreparedAttemptComplete | PreparedAttemptFail
TerminalRedeliveryWait: TypeAlias = Callable[[], Awaitable[bool]]


def is_terminal_command(value: object, /) -> TypeGuard[TerminalCommand]:
    return type(value) in (PreparedAttemptComplete, PreparedAttemptFail)


def terminal_command_sha256(command: TerminalCommand, /) -> str:
    if not is_terminal_command(command):
        raise _run_outcome.FatalRunError("terminal_command_type")
    return "sha256:" + sha256(command.canonical_body).hexdigest()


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


async def deliver_terminal_command(
    command: TerminalCommand,
    /,
    *,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    provider_client: TerminalDeliveryProviderClient,
    wait_before_redelivery: TerminalRedeliveryWait,
) -> _run_outcome.TerminalCommandOutcome:
    """Deliver one exact command until receipt or bounded reconciliation."""

    if not is_terminal_command(command):
        raise _run_outcome.FatalRunError("terminal_command_type")
    provider_client = require_terminal_delivery_provider_client(provider_client)
    _require_callable_callbacks(wait_before_redelivery)
    execution_attempt_ref = command.execution_attempt_ref
    command_sha256 = terminal_command_sha256(command)
    if type(command) is PreparedAttemptComplete:
        try:
            outcome, commit_possible = await _deliver_terminal(
                lambda: provider_client.complete_attempt(command),
                prior_commit_possible=False,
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
        except _InvalidRetryDecision as error:
            raise _run_outcome.FatalRunError(
                error.reason,
                reconciliation=_retry_failure_reconciliation(
                    command,
                    provider_attempt_key=provider_attempt_key,
                    error=error,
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
        raise _run_outcome.FatalRunError("terminal_command_type")
    try:
        outcome, commit_possible = await _deliver_terminal(
            lambda: provider_client.fail_attempt(command),
            prior_commit_possible=False,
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
    except _InvalidRetryDecision as error:
        raise _run_outcome.FatalRunError(
            error.reason,
            reconciliation=_retry_failure_reconciliation(
                command,
                provider_attempt_key=provider_attempt_key,
                error=error,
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



def _retry_failure_reconciliation(
    command: TerminalCommand,
    *,
    provider_attempt_key: str,
    error: _InvalidRetryDecision,
) -> _run_outcome.CompleteReconciliationNeeded | _run_outcome.FailReconciliationNeeded:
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
    return _terminal_reconciliation_for_command(
        command,
        provider_attempt_key=provider_attempt_key,
        reason=reason,
    )

def is_terminal_delivery_uncertainty(
    value: object,
    /,
) -> TypeGuard[
    _run_outcome.CompleteReconciliationNeeded
    | _run_outcome.FailReconciliationNeeded
]:
    return (
        _run_outcome.is_terminal_reconciliation_evidence(value)
        and value.reason
        in {
            _run_outcome.TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            _run_outcome.TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        }
        and value.protocol_failure_reason is None
    )
