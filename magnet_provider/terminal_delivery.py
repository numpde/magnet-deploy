"""Own exact complete/fail delivery, uncertainty, and reconciliation evidence."""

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
from magnet_provider.terminal_outbox import DurableTerminalClient
from magnet_provider.terminal_conditions import publish_terminal_condition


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
        *,
        commit_certainty: _provider_protocol.ExecutionAttemptCommitCertainty,
    ) -> None:
        self.reason = "terminal_redelivery_retry_result"
        self.commit_certainty = commit_certainty
        super().__init__(self.reason)


def _terminal_delivery_uncertainty_reason(
    commit_certainty: _provider_protocol.ExecutionAttemptCommitCertainty,
    /,
) -> _run_outcome.TerminalDeliveryEvidenceReason:
    if (
        commit_certainty
        is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
    ):
        return _run_outcome.TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE
    return _run_outcome.TerminalDeliveryEvidenceReason.DELIVERY_PROVEN_NOT_COMMITTED


def _terminal_delivery_evidence_reason(
    outcome: (
        _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ),
    *,
    cumulative_commit_certainty: (
        _provider_protocol.ExecutionAttemptCommitCertainty
    ),
) -> _run_outcome.TerminalDeliveryEvidenceReason:
    """Classify terminal evidence without downgrading earlier ambiguity."""

    if type(outcome) in (
        _provider_protocol.ExecutionAttemptUnavailable,
        _provider_protocol.ProviderProtocolFailure,
    ):
        return _terminal_delivery_uncertainty_reason(
            cumulative_commit_certainty
        )
    if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
        # Exact prior commitment would replay. These authoritative stored-state
        # answers therefore resolve, rather than downgrade, transport ambiguity.
        return _run_outcome.TerminalDeliveryEvidenceReason.EXECUTION_ATTEMPT_NOT_FOUND
    if type(outcome) is _provider_protocol.ExecutionAttemptConflict:
        return _run_outcome.TerminalDeliveryEvidenceReason.EXECUTION_ATTEMPT_CONFLICT
    raise AssertionError("terminal delivery fact type was not closed")


async def _deliver_terminal(
    deliver: _TerminalDeliveryCall,
    *,
    wait_before_redelivery: TerminalRedeliveryWait,
    prior_uncertainty: bool = False,
    before_send: Callable[[], None] | None = None,
    observe_send: Callable[[object], None] | None = None,
) -> tuple[
    _provider_protocol.TerminalDeliveryOutcome,
    _provider_protocol.ExecutionAttemptCommitCertainty,
]:
    """Pace exact redelivery while retaining cumulative commit uncertainty."""

    commit_certainty = (
        _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        if prior_uncertainty else
        _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
    )
    while True:
        if before_send is not None:
            before_send()
        try:
            outcome = await deliver()
        except Exception:
            # Keep adapter failures distinct from failures in process-owned
            # pacing or status publication; only the former is delivery-ambiguous.
            raise _TerminalAdapterRaised from None
        if observe_send is not None:
            observe_send(outcome)
        if (
            type(outcome)
            in {
                _provider_protocol.ExecutionAttemptUnavailable,
                _provider_protocol.ProviderProtocolFailure,
            }
            and outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            commit_certainty = (
                _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            )
        if type(outcome) is not _provider_protocol.ExecutionAttemptUnavailable:
            return outcome, commit_certainty
        # Callback exceptions, including process cutoff and cancellation, remain
        # owned by the caller's lifecycle boundary.
        retry = await wait_before_redelivery()
        if type(retry) is not bool:
            raise _InvalidRetryDecision(
                commit_certainty=commit_certainty,
            ) from None
        if not retry:
            return outcome, commit_certainty


async def _deliver_terminal_command(
    command: TerminalCommand,
    /,
    *,
    event_logging: ProviderEventLogging,
    provider_attempt_key: str,
    provider_client: TerminalDeliveryProviderClient,
    wait_before_redelivery: TerminalRedeliveryWait,
    confirm_receipt: Callable[[bytes], None] | None = None,
    prior_uncertainty: bool = False,
    before_send: Callable[[], None] | None = None,
    observe_send: Callable[[object], None] | None = None,
) -> _run_outcome.TerminalCommandOutcome:
    """Deliver one exact command until receipt or bounded terminal evidence."""

    command_sha256 = terminal_command_sha256(command)
    provider_client = require_terminal_delivery_provider_client(provider_client)
    if not callable(wait_before_redelivery):
        raise ValueError("terminal delivery callback is invalid")
    execution_attempt_ref = command.execution_attempt_ref
    if type(command) is PreparedAttemptComplete:
        try:
            outcome, commit_certainty = await _deliver_terminal(
                lambda: provider_client.complete_attempt(command),
                wait_before_redelivery=wait_before_redelivery,
                prior_uncertainty=prior_uncertainty,
                before_send=before_send, observe_send=observe_send,
            )
        except _TerminalAdapterRaised:
            raise _run_outcome.FatalRunError(
                "provider_complete_delivery_exception",
                evidence=_run_outcome.CompleteDeliveryUncertainty(
                    reason=(
                        _run_outcome.TerminalDeliveryEvidenceReason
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
                evidence=_run_outcome.CompleteDeliveryUncertainty(
                    reason=_terminal_delivery_uncertainty_reason(
                        error.commit_certainty
                    ),
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        if type(outcome) is _provider_protocol.ProviderProtocolFailure:
            reconciliation = _run_outcome.CompleteReconciliationNeeded(
                reason=_terminal_delivery_evidence_reason(
                    outcome,
                    cumulative_commit_certainty=commit_certainty,
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
                protocol_failure_reason=outcome.reason,
            )
            raise _run_outcome.FatalRunError(
                f"provider_complete_delivery:{outcome.reason.value}",
                evidence=reconciliation,
            ) from None
        if type(outcome) is _provider_protocol.ExecutionAttemptUnavailable:
            return _run_outcome.CompleteDeliveryUncertainty(
                reason=_terminal_delivery_evidence_reason(
                    outcome,
                    cumulative_commit_certainty=commit_certainty,
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            )
        if type(outcome) in (
            _provider_protocol.ExecutionAttemptNotFound,
            _provider_protocol.ExecutionAttemptConflict,
        ):
            return _run_outcome.CompleteReconciliationNeeded(
                reason=_terminal_delivery_evidence_reason(
                    outcome,
                    cumulative_commit_certainty=commit_certainty,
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
                evidence=_run_outcome.InvalidCompleteResponseEvidence(
                    reason=exc.reason,
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        except CompleteResponseDrift as exc:
            raise _run_outcome.FatalRunError(
                f"drifting_complete_response:{exc.reason}",
                evidence=_run_outcome.DriftingCompleteResponseEvidence(
                    reason=exc.reason,
                    provider_attempt_key=provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    terminal_command_sha256=command_sha256,
                ),
            ) from None
        if confirm_receipt is not None:
            confirm_receipt(outcome)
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
        outcome, commit_certainty = await _deliver_terminal(
            lambda: provider_client.fail_attempt(command),
            wait_before_redelivery=wait_before_redelivery,
            prior_uncertainty=prior_uncertainty,
                before_send=before_send, observe_send=observe_send,
        )
    except _TerminalAdapterRaised:
        raise _run_outcome.FatalRunError(
            "provider_fail_delivery_exception",
            evidence=_run_outcome.FailDeliveryUncertainty(
                reason=(
                    _run_outcome.TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    except _InvalidRetryDecision as error:
        raise _run_outcome.FatalRunError(
            error.reason,
            evidence=_run_outcome.FailDeliveryUncertainty(
                reason=_terminal_delivery_uncertainty_reason(
                    error.commit_certainty
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    if type(outcome) is _provider_protocol.ProviderProtocolFailure:
        reconciliation = _run_outcome.FailReconciliationNeeded(
            reason=_terminal_delivery_evidence_reason(
                outcome,
                cumulative_commit_certainty=commit_certainty,
            ),
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=command_sha256,
            protocol_failure_reason=outcome.reason,
        )
        raise _run_outcome.FatalRunError(
            f"provider_fail_delivery:{outcome.reason.value}",
            evidence=reconciliation,
        ) from None
    if type(outcome) is _provider_protocol.ExecutionAttemptUnavailable:
        return _run_outcome.FailDeliveryUncertainty(
            reason=_terminal_delivery_evidence_reason(
                outcome,
                cumulative_commit_certainty=commit_certainty,
            ),
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
            terminal_command_sha256=command_sha256,
        )
    if type(outcome) in (
        _provider_protocol.ExecutionAttemptNotFound,
        _provider_protocol.ExecutionAttemptConflict,
    ):
        return _run_outcome.FailReconciliationNeeded(
            reason=_terminal_delivery_evidence_reason(
                outcome,
                cumulative_commit_certainty=commit_certainty,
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
            evidence=_run_outcome.InvalidFailResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    except FailResponseDrift as exc:
        raise _run_outcome.FatalRunError(
            f"drifting_fail_response:{exc.reason}",
            evidence=_run_outcome.DriftingFailResponseEvidence(
                reason=exc.reason,
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
                terminal_command_sha256=command_sha256,
            ),
        ) from None
    if confirm_receipt is not None:
        confirm_receipt(outcome)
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


async def deliver_terminal_command(
    command: TerminalCommand, /, *, event_logging: ProviderEventLogging,
    provider_attempt_key: str, provider_client: TerminalDeliveryProviderClient,
    wait_before_redelivery: TerminalRedeliveryWait,
) -> _run_outcome.TerminalCommandOutcome:
    outbox = (provider_client.terminal_outbox
              if type(provider_client) is DurableTerminalClient else None)
    if outbox is not None:
        outbox.retain(provider_attempt_key, command)
    async def wait_with_condition():
        retry = await wait_before_redelivery()
        if retry is True and outbox is not None:
            await publish_terminal_condition(provider_client, provider_attempt_key, command, "retrying")
        return retry
    try:
        outcome = await _deliver_terminal_command(
            command, event_logging=event_logging,
            provider_attempt_key=provider_attempt_key,
            provider_client=provider_client,
            wait_before_redelivery=wait_with_condition,
            prior_uncertainty=False if outbox is None else outbox.prior_uncertainty(provider_attempt_key),
            before_send=None if outbox is None else lambda: outbox.begin_send(provider_attempt_key),
            observe_send=None if outbox is None else lambda result: outbox.observe_send(provider_attempt_key, result),
            confirm_receipt=(None if outbox is None else
                             lambda raw: outbox.confirm(provider_attempt_key, command, raw)),
        )
    except _run_outcome.FatalRunError:
        if outbox is not None:
            outbox.hold(provider_attempt_key)
            if outbox.recovery_context(provider_attempt_key)[0] == "held":
                await publish_terminal_condition(provider_client, provider_attempt_key, command, "held")
        raise
    if outbox is not None:
        if (type(outcome) not in {AttemptCompleteReceipt, AttemptFailReceipt}
                and not _run_outcome.is_terminal_delivery_uncertainty(outcome)):
            outbox.hold(provider_attempt_key)
            if outbox.recovery_context(provider_attempt_key)[0] == "held":
                await publish_terminal_condition(provider_client, provider_attempt_key, command, "held")
    return outcome
