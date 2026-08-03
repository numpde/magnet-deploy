"""Own one selected Job's provider-API lifecycle without model semantics.

The controller orders input read, Attempt start, concurrent cancellation
observation and analysis, and exact terminal retention before delivery. The
process root supplies pacing and health publication; the injected processor
supplies analysis-specific interpretation and execution.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import math
from typing import TypeAlias

import magnet_provider.analysis_contract as _analysis
import magnet_provider.job_feed as _job_feed
import magnet_provider.provider_events as _events
import magnet_provider.provider_protocol as _provider_protocol
import magnet_provider.run_outcome as _run_outcome
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_identity import (
    provider_attempt_key as derive_provider_attempt_key,
)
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
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.attempt_read import (
    AttemptReadResponseDrift,
    AttemptSnapshot,
    InvalidAttemptReadResponse,
    parse_attempt_read_response,
)
from magnet_provider.attempt_progress import (
    AttemptProgressError,
    AttemptProgressPhase,
    InvalidProgressResponse,
    PreparedAttemptProgress,
    ProgressResponseDrift,
    parse_attempt_progress_response,
    prepare_attempt_progress,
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
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentStore,
    TerminalIntentUnavailable,
    terminal_command_sha256,
)


_AnalysisRetryLoopExit: TypeAlias = (
    _analysis.AnalysisSucceeded
    | _analysis.ClassifiedAnalysisFailure
    | _analysis.AnalysisIndeterminate
)


@dataclass(slots=True)
class _AttemptProgressState:
    last_attempted_phase: AttemptProgressPhase | None = None
    last_attempted_condition_code: str | None = None


@dataclass(frozen=True, slots=True)
class _BoundAttemptProgressReporter:
    """Bind generic phases to one freshly admitted Server A attempt.

    Remote rejection or uncertainty is logged and absorbed because progress is
    observation, not lifecycle authority. Invalid local values and impossible
    adapter result types still raise so the controller preserves the attempt
    for reconciliation.
    """

    provider_client: _provider_protocol.ProviderProtocolClient
    event_logging: ProviderEventLogging
    provider_attempt_key: str
    execution_attempt_ref: str
    _state: _AttemptProgressState = field(
        default_factory=_AttemptProgressState,
        init=False,
        repr=False,
        compare=False,
    )

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        if self._state.last_attempted_phase is AttemptProgressPhase.RUNNING:
            if phase is not AttemptProgressPhase.RUNNING:
                raise _ProgressReportingError
        command_failed = False
        try:
            command = prepare_attempt_progress(
                execution_attempt_ref=self.execution_attempt_ref,
                phase=phase,
                condition_code=self._state.last_attempted_condition_code,
            )
        except AttemptProgressError:
            command_failed = True
        if command_failed:
            raise _ProgressReportingError
        if (
            phase is self._state.last_attempted_phase
            and command.condition_code
            == self._state.last_attempted_condition_code
        ):
            return
        await self._submit(command)

    async def report_condition(self, condition_code: str | None, /) -> None:
        phase = self._state.last_attempted_phase
        if phase is None:
            raise _ProgressReportingError
        command_failed = False
        try:
            command = prepare_attempt_progress(
                execution_attempt_ref=self.execution_attempt_ref,
                phase=phase,
                condition_code=condition_code,
            )
        except AttemptProgressError:
            command_failed = True
        if command_failed:
            raise _ProgressReportingError
        if condition_code == self._state.last_attempted_condition_code:
            return
        await self._submit(command)

    async def _submit(self, command: PreparedAttemptProgress, /) -> None:
        # Progress is best-effort observation. Remember the invocation before
        # I/O because an unconfirmed response may still mean Server A committed
        # it; replaying that snapshot would invent operational retry traffic.
        self._state.last_attempted_phase = command.phase
        self._state.last_attempted_condition_code = command.condition_code
        adapter_failed = False
        try:
            delivery = await self.provider_client.report_attempt_progress(command)
        except Exception:
            adapter_failed = True
        # Raise outside the adapter handler so private remote detail cannot
        # survive as this boundary failure's exception context.
        if adapter_failed:
            raise _ProgressAdapterRaised
        if type(delivery) is bytes:
            try:
                confirmed_at = parse_attempt_progress_response(
                    delivery,
                    command=command,
                )
            except InvalidProgressResponse as exc:
                reason = f"invalid_response:{exc.reason}"
            except ProgressResponseDrift as exc:
                reason = f"response_drift:{exc.reason}"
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
                f"protocol:{delivery.reason.value}:"
                f"{delivery.commit_certainty.value}"
            )
        else:
            raise _ProgressReportingError
        # Keep an unconfirmed observation visible without converting completed
        # analysis work into an invented scientific failure or reconciliation
        # requirement. The reason retains commit uncertainty for operators.
        self.event_logging.emit(
            _events.ProgressUnconfirmed(
                bound_provider_attempt_key=self.provider_attempt_key,
                bound_execution_attempt_ref=self.execution_attempt_ref,
                phase=command.phase,
                delivery_condition_code=command.condition_code,
                reason=reason,
            )
        )


class _ProgressReportingError(RuntimeError):
    """A progress failure requires controller-owned classification."""


class _ProgressAdapterRaised(_ProgressReportingError):
    """The provider adapter raised while submitting a progress snapshot."""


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


_TerminalDeliveryCall: TypeAlias = Callable[
    [], Awaitable[_provider_protocol.TerminalDeliveryOutcome]
]


# Store retries share only a typed cause and callable shape. Distinct parameter
# names preserve whether retention or retirement is blocked; transport
# redelivery has no store error and therefore uses a zero-argument port.
_TerminalStoreRetryWait: TypeAlias = Callable[
    [TerminalIntentUnavailable], Awaitable[bool]
]
_TerminalRedeliveryWait: TypeAlias = Callable[[], Awaitable[bool]]
_AttemptObservationAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
_AttemptObservationWait: TypeAlias = Callable[[], Awaitable[bool]]
_AnalysisAvailability: TypeAlias = Callable[[bool], Awaitable[bool]]
_AnalysisRetryWait: TypeAlias = Callable[[], Awaitable[bool]]


class _TerminalAdapterRaised(RuntimeError):
    """The provider adapter raised while an exact terminal command was sent."""


async def _deliver_terminal(
    deliver: _TerminalDeliveryCall,
    *,
    prior_commit_possible: bool,
    wait_before_redelivery: _TerminalRedeliveryWait,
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
    wait_before_redelivery: _TerminalRedeliveryWait,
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
            if (
                type(outcome) is _provider_protocol.ExecutionAttemptConflict
                and await _completion_conflict_is_job_cancellation(
                    provider_client=provider_client,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=intent.job_ref,
                )
            ):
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
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentStore,
    provider_client: _provider_protocol.ProviderProtocolClient,
    prior_delivery_commit_possible: bool,
    wait_before_redelivery: _TerminalRedeliveryWait,
    wait_before_retirement_retry: _TerminalStoreRetryWait,
) -> _run_outcome.TerminalIntentOutcome:
    """Deliver an existing obligation without downgrading earlier uncertainty.

    The caller supplies the policy snapshot because this operation is used by
    both a selected-Job lifecycle and startup recovery. Each owner chooses once
    for its larger observation instead of this shared step reloading midstream.
    """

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


async def _retain_and_deliver_terminal_intent(
    *,
    event_logging: ProviderEventLogging,
    terminal_intents: TerminalIntentStore,
    provider_attempt_key: str,
    job_ref: str,
    command: PreparedAttemptComplete | PreparedAttemptFail,
    provider_client: _provider_protocol.ProviderProtocolClient,
    wait_before_retention_retry: _TerminalStoreRetryWait,
    wait_before_redelivery: _TerminalRedeliveryWait,
    wait_before_retirement_retry: _TerminalStoreRetryWait,
) -> _run_outcome.TerminalIntentOutcome:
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
    command: PreparedAttemptComplete | PreparedAttemptFail,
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


async def run_one(
    selection: _job_feed.SelectedJob,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    authority: _analysis.RunAuthority,
    provider_client: _provider_protocol.ProviderProtocolClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    terminal_intents: TerminalIntentStore,
    report_attempt_observation_availability: _AttemptObservationAvailability,
    wait_before_attempt_observation: _AttemptObservationWait,
    report_analysis_availability: _AnalysisAvailability,
    wait_before_analysis_retry: _AnalysisRetryWait,
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_retention_retry: _TerminalStoreRetryWait,
    wait_before_terminal_redelivery: _TerminalRedeliveryWait,
    wait_before_terminal_retirement_retry: _TerminalStoreRetryWait,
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
    report_attempt_observation_availability: _AttemptObservationAvailability,
    wait_before_attempt_observation: _AttemptObservationWait,
    report_analysis_availability: _AnalysisAvailability,
    wait_before_analysis_retry: _AnalysisRetryWait,
    maximum_cancellation_observation_gap_seconds: float,
    wait_before_terminal_retention_retry: _TerminalStoreRetryWait,
    wait_before_terminal_redelivery: _TerminalRedeliveryWait,
    wait_before_terminal_retirement_retry: _TerminalStoreRetryWait,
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
        outcome = await _process_while_job_is_active(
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
            progress=_BoundAttemptProgressReporter(
                provider_client=provider_client,
                event_logging=event_logging,
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=execution_attempt_ref,
            ),
        )
    except _JobCancellationObserved:
        return _run_outcome.JobCancelled(
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=execution_attempt_ref,
        )
    except _AttemptObservationError as exc:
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
    except _ProgressReportingError:
        reason = _run_outcome.AnalysisReconciliationReason.PROGRESS_REPORTING_FAILURE
        raise _run_outcome.FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    except _InvalidProcessorAnalysisOutcome:
        reason = _run_outcome.AnalysisReconciliationReason.INVALID_OUTCOME_TYPE
        raise _run_outcome.FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
    except Exception:
        reason = _run_outcome.AnalysisReconciliationReason.PROCESSOR_EXCEPTION
        raise _run_outcome.FatalRunError(
            reason.value,
            reconciliation=analysis_reconciliation(reason),
        ) from None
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
        return await _retain_and_deliver_terminal_intent(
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
    return await _retain_and_deliver_terminal_intent(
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


class _JobCancellationObserved(Exception):
    """The processor has stopped after an authoritative cancellation read."""


class _AttemptObservationError(Exception):
    """Attempt observation cannot safely authorize continued local work."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


class _InvalidProcessorAnalysisOutcome(RuntimeError):
    """The processor returned outside its closed outcome vocabulary."""


async def _process_while_job_is_active(
    request: _analysis.AnalysisRequest,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    analysis_kind_ref: str,
    job_ref: str,
    execution_attempt_ref: str,
    provider_client: _provider_protocol.ProviderProtocolClient,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    report_observation_availability: _AttemptObservationAvailability,
    wait_before_observation: _AttemptObservationWait,
    report_analysis_availability: _AnalysisAvailability,
    wait_before_analysis_retry: _AnalysisRetryWait,
    maximum_observation_gap_seconds: float,
    progress: _BoundAttemptProgressReporter,
) -> _AnalysisRetryLoopExit:
    """Run opaque analysis only while Server A still reports an active Job.

    A successful read is required before work begins. During work, read loss is
    paced but never called cancellation; completion remains bounded by the
    processor's own contract. Any authoritative cancellation or contradictory
    Attempt fact first cancels and joins the processor, so no local task escapes
    after this function reports the backward lifecycle signal.
    """

    if (
        type(maximum_observation_gap_seconds) not in (int, float)
        or not math.isfinite(maximum_observation_gap_seconds)
        or maximum_observation_gap_seconds <= 0
    ):
        raise _AttemptObservationError("invalid_maximum_gap")
    initial_read_unavailable = False
    initial_deadline = (
        asyncio.get_running_loop().time() + maximum_observation_gap_seconds
    )
    while True:
        try:
            async with asyncio.timeout_at(initial_deadline):
                snapshot = await _read_attempt_snapshot(
                    provider_client=provider_client,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=job_ref,
                )
                if snapshot is None and not await wait_before_observation():
                    raise _AttemptObservationError("control_stopped")
        except TimeoutError:
            raise _AttemptObservationError("unavailable_too_long") from None
        if snapshot is not None:
            _require_active_snapshot(snapshot)
            if initial_read_unavailable and not await report_observation_availability(
                True
            ):
                raise _AttemptObservationError("control_stopped")
            break
        if not initial_read_unavailable:
            initial_read_unavailable = True
            if not await report_observation_availability(False):
                raise _AttemptObservationError("control_stopped")

    analysis = asyncio.create_task(
        _process_until_available(
            request,
            event_logging=event_logging,
            implementation_ref=implementation_ref,
            analysis_kind_ref=analysis_kind_ref,
            execution_attempt_ref=execution_attempt_ref,
            analysis_processor=analysis_processor,
            progress=progress,
            report_availability=report_analysis_availability,
            wait_before_retry=wait_before_analysis_retry,
        ),
        name="provider-analysis",
    )
    observation = asyncio.create_task(
        _observe_attempt(
            provider_client=provider_client,
            execution_attempt_ref=execution_attempt_ref,
            job_ref=job_ref,
            report_observation_availability=(
                report_observation_availability
            ),
            wait_before_observation=wait_before_observation,
            last_success_at=asyncio.get_running_loop().time(),
            maximum_observation_gap_seconds=maximum_observation_gap_seconds,
        ),
        name="provider-attempt-observation",
    )
    try:
        done, _ = await asyncio.wait(
            {analysis, observation},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if observation in done:
            analysis_was_running = not analysis.done()
            analysis.cancel()
            analysis_failed_to_stop, owner_cancelled = await _join_after_cancel(
                analysis,
                cancellation_requested=analysis_was_running,
            )
            if owner_cancelled:
                raise asyncio.CancelledError
            if analysis_failed_to_stop:
                raise _AttemptObservationError("analysis_stop_failed")
            observed = observation.result()
            _require_active_snapshot(observed)
            raise AssertionError("active observation unexpectedly ended")
        observation_was_running = not observation.done()
        observation.cancel()
        observation_failed_to_stop, owner_cancelled = await _join_after_cancel(
            observation,
            cancellation_requested=observation_was_running,
        )
        if owner_cancelled:
            raise asyncio.CancelledError
        if observation_failed_to_stop:
            raise _AttemptObservationError("observer_stop_failed")
        return analysis.result()
    except BaseException:
        # Outer cancellation and local failures still close both owners before
        # this frame releases their request and lifecycle identities.
        analysis_was_running = not analysis.done()
        observation_was_running = not observation.done()
        analysis.cancel()
        observation.cancel()
        await _join_after_cancel(
            analysis,
            cancellation_requested=analysis_was_running,
        )
        await _join_after_cancel(
            observation,
            cancellation_requested=observation_was_running,
        )
        raise


async def _process_until_available(
    request: _analysis.AnalysisRequest,
    *,
    event_logging: ProviderEventLogging,
    implementation_ref: str,
    analysis_kind_ref: str,
    execution_attempt_ref: str,
    analysis_processor: _analysis.ProviderAnalysisProcessor,
    progress: _BoundAttemptProgressReporter,
    report_availability: _AnalysisAvailability,
    wait_before_retry: _AnalysisRetryWait,
) -> _AnalysisRetryLoopExit:
    """Repeat only when the processor explicitly authorizes re-invocation.

    A process-root callback may decline retry pacing or availability
    publication. Lifecycle control then cannot safely advance the started
    Attempt, even if the processor has just produced determinate evidence, so
    this boundary returns ``AnalysisIndeterminate`` for reconciliation.
    """

    unavailability_kind: str | None = None
    retry_count = 0
    retry_started = False

    async def report_condition_best_effort(
        condition_code: str | None,
    ) -> None:
        try:
            await progress.report_condition(condition_code)
        except _ProgressAdapterRaised:
            # Retry policy owns this observation separately from ordinary phase
            # reporting: losing it must not change the scientific outcome.
            reason = "condition_delivery_exception"
            event_logging.emit(
                _events.ProgressUnconfirmed(
                    request_provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    retry_condition_code=condition_code,
                    reason=reason,
                    implementation_ref=implementation_ref,
                    analysis_kind_ref=analysis_kind_ref,
                )
            )

    async def return_after_recovery(
        outcome: _AnalysisRetryLoopExit,
    ) -> _AnalysisRetryLoopExit:
        if unavailability_kind is None:
            return outcome
        if not await report_availability(True):
            control_stage = "recovery_publication"
            event_logging.emit(
                _events.AnalysisRetryStoppedByControl(
                    provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    unavailability_kind=unavailability_kind,
                    retry_count=retry_count,
                    control_stage=control_stage,
                    implementation_ref=implementation_ref,
                    analysis_kind_ref=analysis_kind_ref,
                )
            )
            return _analysis.AnalysisIndeterminate()
        await report_condition_best_effort(None)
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
            outcome: object = await analysis_processor.process(
                request,
                progress=progress,
            )
            if type(outcome) not in (
                _analysis.AnalysisSucceeded,
                _analysis.ClassifiedAnalysisFailure,
                _analysis.AnalysisIndeterminate,
                _analysis.AnalysisUnavailable,
            ):
                event_logging.emit(
                    _events.AnalysisOutcomeInvalid(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
                raise _InvalidProcessorAnalysisOutcome
            if type(outcome) is _analysis.AnalysisSucceeded:
                return await return_after_recovery(outcome)
            if type(outcome) is _analysis.ClassifiedAnalysisFailure:
                return await return_after_recovery(outcome)
            if type(outcome) is _analysis.AnalysisIndeterminate:
                return await return_after_recovery(outcome)
            if unavailability_kind is None:
                unavailability_kind = outcome.kind
                if not await report_availability(False):
                    control_stage = "unavailable_publication"
                    event_logging.emit(
                        _events.AnalysisRetryStoppedByControl(
                            provider_attempt_key=request.provider_attempt_key,
                            execution_attempt_ref=execution_attempt_ref,
                            unavailability_kind=unavailability_kind,
                            retry_count=retry_count,
                            control_stage=control_stage,
                            implementation_ref=implementation_ref,
                            analysis_kind_ref=analysis_kind_ref,
                        )
                    )
                    return _analysis.AnalysisIndeterminate()
                await report_condition_best_effort(unavailability_kind)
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
                await report_condition_best_effort(unavailability_kind)
                event_logging.emit(
                    _events.AnalysisRetryKindChanged(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        previous_unavailability_kind=(
                            previous_unavailability_kind
                        ),
                        unavailability_kind=unavailability_kind,
                        retry_count=retry_count,
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
            retry_count += 1
            if not await wait_before_retry():
                control_stage = "retry_wait"
                event_logging.emit(
                    _events.AnalysisRetryStoppedByControl(
                        provider_attempt_key=request.provider_attempt_key,
                        execution_attempt_ref=execution_attempt_ref,
                        unavailability_kind=unavailability_kind,
                        retry_count=retry_count,
                        control_stage=control_stage,
                        implementation_ref=implementation_ref,
                        analysis_kind_ref=analysis_kind_ref,
                    )
                )
                return _analysis.AnalysisIndeterminate()
    except asyncio.CancelledError:
        if retry_started:
            control_stage = "task_cancelled"
            event_logging.emit(
                _events.AnalysisRetryCancelled(
                    provider_attempt_key=request.provider_attempt_key,
                    execution_attempt_ref=execution_attempt_ref,
                    unavailability_kind=unavailability_kind,
                    retry_count=retry_count,
                    control_stage=control_stage,
                    implementation_ref=implementation_ref,
                    analysis_kind_ref=analysis_kind_ref,
                )
            )
        raise


async def _observe_attempt(
    *,
    provider_client: _provider_protocol.ProviderProtocolClient,
    execution_attempt_ref: str,
    job_ref: str,
    report_observation_availability: _AttemptObservationAvailability,
    wait_before_observation: _AttemptObservationWait,
    last_success_at: float,
    maximum_observation_gap_seconds: float,
) -> AttemptSnapshot:
    """Return the first lifecycle change within the bounded read-loss policy."""

    unavailable = False
    deadline = last_success_at + maximum_observation_gap_seconds
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                if not await wait_before_observation():
                    raise _AttemptObservationError("control_stopped")
                snapshot = await _read_attempt_snapshot(
                    provider_client=provider_client,
                    execution_attempt_ref=execution_attempt_ref,
                    job_ref=job_ref,
                )
        except TimeoutError:
            raise _AttemptObservationError("unavailable_too_long") from None
        if snapshot is None:
            if not unavailable:
                unavailable = True
                if not await report_observation_availability(False):
                    raise _AttemptObservationError("control_stopped")
            continue
        if unavailable:
            # A terminal or cancelled snapshot ends this observer. The caller
            # must join local analysis and publish that effect before health
            # can truthfully return to ready.
            if _is_active_snapshot(snapshot):
                unavailable = False
                if not await report_observation_availability(True):
                    raise _AttemptObservationError("control_stopped")
        deadline = (
            asyncio.get_running_loop().time()
            + maximum_observation_gap_seconds
        )
        if not _is_active_snapshot(snapshot):
            return snapshot


async def _read_attempt_snapshot(
    *,
    provider_client: _provider_protocol.ProviderProtocolClient,
    execution_attempt_ref: str,
    job_ref: str,
) -> AttemptSnapshot | None:
    try:
        outcome = await provider_client.read_execution_attempt(
            execution_attempt_ref
        )
    except Exception:
        raise _AttemptObservationError("delivery_exception") from None
    if type(outcome) is _provider_protocol.ExecutionAttemptReadUnavailable:
        return None
    if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
        raise _AttemptObservationError("attempt_not_found")
    if type(outcome) is _provider_protocol.ProviderProtocolFailure:
        raise _AttemptObservationError(f"protocol_{outcome.reason.value}")
    if type(outcome) is not bytes:
        raise _AttemptObservationError("outcome_type")
    try:
        return parse_attempt_read_response(
            outcome,
            expected_execution_attempt_ref=execution_attempt_ref,
            expected_job_ref=job_ref,
        )
    except InvalidAttemptReadResponse as exc:
        raise _AttemptObservationError(f"invalid_response_{exc.reason}") from None
    except AttemptReadResponseDrift as exc:
        raise _AttemptObservationError(f"response_drift_{exc.reason}") from None


def _is_active_snapshot(snapshot: AttemptSnapshot) -> bool:
    return (
        snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "submitted"
    )


async def _completion_conflict_is_job_cancellation(
    *,
    provider_client: _provider_protocol.ProviderProtocolClient,
    execution_attempt_ref: str,
    job_ref: str,
) -> bool:
    """Resolve only the authoritative cancellation race behind a conflict."""

    try:
        snapshot = await _read_attempt_snapshot(
            provider_client=provider_client,
            execution_attempt_ref=execution_attempt_ref,
            job_ref=job_ref,
        )
    except _AttemptObservationError:
        return False
    return (
        snapshot is not None
        and snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "cancelled"
    )


def _require_active_snapshot(snapshot: AttemptSnapshot) -> None:
    if _is_active_snapshot(snapshot):
        return
    if (
        snapshot.attempt_state == "in_progress"
        and snapshot.job_state == "cancelled"
    ):
        raise _JobCancellationObserved
    raise _AttemptObservationError(
        f"attempt_{snapshot.attempt_state}_job_{snapshot.job_state}"
    )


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
