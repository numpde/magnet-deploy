"""Replay process terminal obligations, then close interrupted Attempts."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import cast, Protocol

from magnet_provider.attempt_outcome import (
    PreparedAttemptFail,
    prepare_attempt_fail,
)
from magnet_provider.attempt_read import (
    AttemptSnapshot,
    AttemptReadError,
    parse_attempt_read_response,
)
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    InProgressExecutionAttempt,
    ProviderExecutionAttemptInventoryClient,
    require_provider_execution_attempt_inventory_client,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_pacing import (
    ProviderPace,
    call_provider_pace,
    require_provider_pace,
)
from magnet_provider.provider_policy import (
    StartupAttemptRecoveryDisposition,
    StartupAttemptRecoveryPolicy,
)
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.provider_status import (
    ProviderAttemptRecoveryStatusBoard,
    StatusPublishError,
    require_provider_attempt_recovery_status_board,
)
import magnet_provider.run_outcome as _run_outcome
import magnet_provider.terminal_delivery as _terminal_delivery
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalCommand,
    TerminalIntentError,
    TerminalIntentRuntimeStore,
    TerminalIntentUnavailable,
    is_terminal_command,
    require_terminal_intent_runtime_store,
)


_INVENTORY_LIMIT = 1
_FAILURE_CODE = "provider_execution_interrupted"
_FAILURE_MESSAGE = (
    "The provider process was interrupted before this execution completed."
)


class ProviderAttemptRecoveryClient(
    ProviderExecutionAttemptInventoryClient,
    _provider_protocol.ProviderAttemptReadClient,
    _terminal_delivery.TerminalDeliveryProviderClient,
    Protocol,
):
    """Exact Server A capabilities required by startup Attempt recovery."""


def require_provider_attempt_recovery_client(
    value: object,
    /,
) -> ProviderAttemptRecoveryClient:
    require_provider_execution_attempt_inventory_client(value)
    _provider_protocol.require_provider_attempt_read_client(value)
    _terminal_delivery.require_terminal_delivery_provider_client(value)
    return cast(ProviderAttemptRecoveryClient, value)


class _StartupRecoveryStopped(RuntimeError):
    """Graceful stop interrupted work before a terminal intent was retained."""


class _StartupRecoveryCutoff(RuntimeError):
    """Forced process cutoff interrupted durable terminal retry."""


async def recover_interrupted_provider_attempts(
    *,
    policy: StartupAttemptRecoveryPolicy,
    receipt_only_terminal_intents: tuple[TerminalIntentRuntimeStore, ...],
    startup_cleanup_terminal_intents: TerminalIntentRuntimeStore,
    provider_client: ProviderAttemptRecoveryClient,
    status_board: ProviderAttemptRecoveryStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
) -> int | None:
    """Recover receipt-only and cleanup slots before inventorying stale work."""

    if type(policy) is not StartupAttemptRecoveryPolicy:
        raise TypeError("startup Attempt recovery policy is invalid")
    if policy.disposition is not StartupAttemptRecoveryDisposition.FAIL_INTERRUPTED:
        raise ValueError("startup Attempt recovery disposition is unsupported")
    if type(receipt_only_terminal_intents) is not tuple:
        raise TypeError("receipt-only terminal stores are invalid")
    receipt_only_terminal_intents = tuple(
        require_terminal_intent_runtime_store(store)
        for store in receipt_only_terminal_intents
    )
    startup_cleanup_terminal_intents = require_terminal_intent_runtime_store(
        startup_cleanup_terminal_intents
    )
    provider_client = require_provider_attempt_recovery_client(provider_client)
    status_board = require_provider_attempt_recovery_status_board(status_board)
    if not isinstance(forced_shutdown, asyncio.Event):
        raise TypeError("forced shutdown event is invalid")
    pace = require_provider_pace(pace)
    stop_event = status_board.stop_event
    if stop_event.is_set():
        return 0

    event_logging = ProviderEventLogging.load()
    unavailable_operations: set[str] = set()

    def report_unavailable(operation: str) -> None:
        if operation not in unavailable_operations:
            event_logging.emit(
                _events.StartupAttemptRecoveryUnavailable(
                    operation=operation,
                )
            )
            unavailable_operations.add(operation)
        status_board.set_attempt_recovery_server_available(False)

    def report_recovered(operation: str) -> None:
        if operation in unavailable_operations:
            event_logging.emit(
                _events.StartupAttemptRecoveryRecovered(
                    operation=operation,
                )
            )
            unavailable_operations.remove(operation)
        if not unavailable_operations:
            status_board.set_attempt_recovery_server_available(True)

    for terminal_intents in receipt_only_terminal_intents:
        slot_exit = await _recover_process_terminal_slot(
            terminal_intents=terminal_intents,
            startup_cleanup=False,
            provider_client=provider_client,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            pace=pace,
            retry_interval=policy.retry_interval_seconds,
            event_logging=event_logging,
            report_unavailable=report_unavailable,
            report_recovered=report_recovered,
        )
        if slot_exit is not None:
            return slot_exit
    cleanup_slot_exit = await _recover_process_terminal_slot(
        terminal_intents=startup_cleanup_terminal_intents,
        startup_cleanup=True,
        provider_client=provider_client,
        status_board=status_board,
        forced_shutdown=forced_shutdown,
        pace=pace,
        retry_interval=policy.retry_interval_seconds,
        event_logging=event_logging,
        report_unavailable=report_unavailable,
        report_recovered=report_recovered,
    )
    if cleanup_slot_exit is not None:
        return cleanup_slot_exit

    if stop_event.is_set():
        return 0

    while True:
        if stop_event.is_set():
            return 0
        page = await provider_client.read_execution_attempt_inventory_page(
            limit=_INVENTORY_LIMIT,
            cursor=None,
        )
        if type(page) is ExecutionAttemptInventoryUnavailable:
            report_unavailable("inventory")
            if await call_provider_pace(
                pace,
                stop_event,
                policy.retry_interval_seconds,
            ):
                return 0
            continue
        if type(page) is _provider_protocol.ProviderProtocolFailure:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"startup_attempt_inventory:{page.reason.value}",
            )
        if type(page) is not ExecutionAttemptInventoryPage:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason="startup_attempt_inventory_result",
            )
        if len(page.attempts) > _INVENTORY_LIMIT:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason="startup_attempt_inventory_cardinality",
            )
        report_recovered("inventory")
        if not page.attempts:
            return None

        item = page.attempts[0]
        snapshot = await _read_current_attempt(
            execution_attempt_ref=item.execution_attempt_ref,
            job_ref=item.job_ref,
            provider_client=provider_client,
            status_board=status_board,
            stop_event=stop_event,
            pace=pace,
            retry_interval=policy.retry_interval_seconds,
            event_logging=event_logging,
            report_unavailable=report_unavailable,
            report_recovered=report_recovered,
        )
        if type(snapshot) is int:
            return snapshot
        if snapshot is None or snapshot.attempt_state != "in_progress":
            continue

        outcome = await _fail_interrupted_attempt(
            item,
            terminal_intents=startup_cleanup_terminal_intents,
            provider_client=provider_client,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            stop_event=stop_event,
            pace=pace,
            retry_interval=policy.retry_interval_seconds,
            event_logging=event_logging,
            report_unavailable=report_unavailable,
            report_recovered=report_recovered,
        )
        if outcome is not None:
            return outcome


async def _read_current_attempt(
    *,
    execution_attempt_ref: str,
    job_ref: str,
    provider_client: ProviderAttemptRecoveryClient,
    status_board: ProviderAttemptRecoveryStatusBoard,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    event_logging: ProviderEventLogging,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> AttemptSnapshot | int | None:
    while True:
        if stop_event.is_set():
            return 0
        outcome = await provider_client.read_execution_attempt(
            execution_attempt_ref
        )
        if type(outcome) is _provider_protocol.ExecutionAttemptReadUnavailable:
            report_unavailable("attempt_read")
            if await call_provider_pace(pace, stop_event, retry_interval):
                return 0
            continue
        if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
            report_recovered("attempt_read")
            return None
        if type(outcome) is _provider_protocol.ProviderProtocolFailure:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"startup_attempt_read:{outcome.reason.value}",
            )
        if type(outcome) is not bytes:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason="startup_attempt_read_result",
            )
        try:
            snapshot = parse_attempt_read_response(
                outcome,
                expected_execution_attempt_ref=execution_attempt_ref,
                expected_job_ref=job_ref,
            )
        except AttemptReadError as error:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"startup_attempt_read:{error.reason}",
            )
        report_recovered("attempt_read")
        return snapshot


async def _fail_interrupted_attempt(
    item: InProgressExecutionAttempt,
    *,
    terminal_intents: TerminalIntentRuntimeStore,
    provider_client: ProviderAttemptRecoveryClient,
    status_board: ProviderAttemptRecoveryStatusBoard,
    forced_shutdown: asyncio.Event,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    event_logging: ProviderEventLogging,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> int | None:
    if stop_event.is_set():
        return 0
    command = prepare_attempt_fail(
        execution_attempt_ref=item.execution_attempt_ref,
        failure_code=_FAILURE_CODE,
        failure_message=_FAILURE_MESSAGE,
    )
    callbacks = _TerminalRetryCallbacks(
        status_board=status_board,
        stop_event=stop_event,
        pace=pace,
        retry_interval=retry_interval,
        event_logging=event_logging,
    )
    try:
        intent = await _terminal_delivery.retain_terminal_command(
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            provider_attempt_key=item.provider_attempt_key,
            job_ref=item.job_ref,
            command=command,
            wait_before_retention_retry=callbacks.wait_before_retention_retry,
        )
    except _StartupRecoveryStopped:
        return 0
    except _StartupRecoveryCutoff:
        return 1
    except _run_outcome.FatalRunError as error:
        return await _interpret_terminal_failure(
            error,
            intent=None,
            command=command,
            provider_attempt_key=item.provider_attempt_key,
            job_ref=item.job_ref,
            terminal_intents=terminal_intents,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            event_logging=event_logging,
        )

    try:
        outcome = await _terminal_delivery.deliver_retained_terminal_intent(
            intent,
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            provider_client=provider_client,
            prior_delivery_commit_possible=False,
            wait_before_redelivery=callbacks.wait_before_redelivery,
            wait_before_retirement_retry=callbacks.wait_before_retirement_retry,
        )
    except _StartupRecoveryCutoff:
        return 1
    except _run_outcome.FatalRunError as error:
        return await _interpret_terminal_failure(
            error,
            intent=intent,
            command=command,
            provider_attempt_key=item.provider_attempt_key,
            job_ref=item.job_ref,
            terminal_intents=terminal_intents,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            event_logging=event_logging,
        )
    if (
        type(outcome) is _run_outcome.FailReconciliationNeeded
        and outcome.reason
        is _run_outcome.TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT
    ):
        return await _resolve_cleanup_conflict(
            intent,
            outcome,
            provider_client=provider_client,
            terminal_intents=terminal_intents,
            status_board=status_board,
            stop_event=stop_event,
            pace=pace,
            retry_interval=retry_interval,
            event_logging=event_logging,
            callbacks=callbacks,
            report_unavailable=report_unavailable,
            report_recovered=report_recovered,
        )
    if _run_outcome.is_reconciliation_evidence(outcome):
        return await _hold_reconciliation(
            outcome,
            status_board=status_board,
            event_logging=event_logging,
        )
    if not _run_outcome.is_authoritative_terminal_outcome(outcome):
        raise _run_outcome.FatalRunError("startup_attempt_recovery_outcome")
    status_board.set_attempt_recovery_terminal_redelivery(False)
    return None


async def _resolve_cleanup_conflict(
    intent: TerminalIntent,
    evidence: _run_outcome.FailReconciliationNeeded,
    *,
    provider_client: ProviderAttemptRecoveryClient,
    terminal_intents: TerminalIntentRuntimeStore,
    status_board: ProviderAttemptRecoveryStatusBoard,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    event_logging: ProviderEventLogging,
    callbacks: _TerminalRetryCallbacks,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> int | None:
    snapshot = await _read_current_attempt(
        execution_attempt_ref=intent.command.execution_attempt_ref,
        job_ref=intent.job_ref,
        provider_client=provider_client,
        status_board=status_board,
        stop_event=stop_event,
        pace=pace,
        retry_interval=retry_interval,
        event_logging=event_logging,
        report_unavailable=report_unavailable,
        report_recovered=report_recovered,
    )
    if type(snapshot) is int:
        return snapshot
    if snapshot is None or snapshot.attempt_state == "in_progress":
        return await _hold_reconciliation(
            evidence,
            status_board=status_board,
            event_logging=event_logging,
        )
    event_logging.emit(
        _events.StartupAttemptRecoveryTerminalObserved(
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
            attempt_state=snapshot.attempt_state,
        )
    )
    try:
        await _terminal_delivery.retire_terminal_intent(
            intent,
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            wait_before_retirement_retry=callbacks.wait_before_retirement_retry,
        )
    except _StartupRecoveryCutoff:
        return 1
    except _run_outcome.FatalRunError as error:
        return _recovery_failed(
            status_board,
            event_logging=event_logging,
            reason=error.reason,
        )
    status_board.set_attempt_recovery_terminal_redelivery(False)
    return None


class _TerminalRetryCallbacks:
    def __init__(
        self,
        *,
        status_board: ProviderAttemptRecoveryStatusBoard,
        stop_event: asyncio.Event,
        pace: ProviderPace,
        retry_interval: float,
        event_logging: ProviderEventLogging,
    ) -> None:
        self._status_board = status_board
        self._stop_event = stop_event
        self._pace = pace
        self._retry_interval = retry_interval
        self._event_logging = event_logging
        self._announced: set[type[_events.ProviderEvent]] = set()

    async def wait_before_retention_retry(
        self,
        error: TerminalIntentUnavailable,
    ) -> bool:
        self._announce(
            _events.TerminalRetentionUnavailable(
                operation=error.operation,
                reason=error.reason,
            )
        )
        if await call_provider_pace(
            self._pace,
            self._stop_event,
            self._retry_interval,
        ):
            raise _StartupRecoveryStopped
        return True

    async def wait_before_redelivery(self) -> bool:
        self._announce(_events.TerminalDeliveryUnavailable())
        return await self._wait_after_durable_retry()

    async def wait_before_retirement_retry(
        self,
        error: TerminalIntentUnavailable,
    ) -> bool:
        self._announce(
            _events.TerminalRetirementUnavailable(
                operation=error.operation,
                reason=error.reason,
            )
        )
        return await self._wait_after_durable_retry()

    def _announce(self, event: _events.ProviderEvent) -> None:
        if type(event) not in self._announced:
            self._event_logging.emit(event)
            self._announced.add(type(event))
        self._status_board.set_attempt_recovery_terminal_redelivery(True)

    async def _wait_after_durable_retry(self) -> bool:
        if await call_provider_pace(
            self._pace,
            None,
            self._retry_interval,
        ):
            raise _StartupRecoveryCutoff
        return True


async def _recover_process_terminal_slot(
    *,
    terminal_intents: TerminalIntentRuntimeStore,
    startup_cleanup: bool,
    provider_client: ProviderAttemptRecoveryClient,
    status_board: ProviderAttemptRecoveryStatusBoard,
    forced_shutdown: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    event_logging: ProviderEventLogging,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> int | None:
    phases: set[str] = set()

    def report_store_unavailable(
        phase: str,
        error: TerminalIntentUnavailable,
    ) -> None:
        if phase not in phases:
            event_logging.emit(
                _events.TerminalIntentStoreUnavailable(
                    operation=error.operation,
                    reason=error.reason,
                )
            )
            phases.add(phase)
        status_board.set_attempt_recovery_terminal_redelivery(True)

    while True:
        try:
            claim_result = terminal_intents.acquire_runtime_ownership()
            if claim_result is not None:
                return _recovery_failed(
                    status_board,
                    event_logging=event_logging,
                    reason="startup_terminal_intent_claim_result",
                )
            break
        except TerminalIntentUnavailable as error:
            report_store_unavailable("claim", error)
            if await call_provider_pace(
                pace,
                status_board.stop_event,
                retry_interval,
            ):
                return 0
        except TerminalIntentError as error:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"startup_terminal_intent_{error.operation}_{error.reason}",
            )

    while True:
        try:
            loaded = terminal_intents.load()
            if loaded is not None and type(loaded) is not TerminalIntent:
                return _recovery_failed(
                    status_board,
                    event_logging=event_logging,
                    reason="startup_terminal_intent_load_result",
                )
            intent: TerminalIntent | None = loaded
            break
        except TerminalIntentUnavailable as error:
            report_store_unavailable("load", error)
            if await call_provider_pace(
                pace,
                status_board.stop_event,
                retry_interval,
            ):
                return 0
        except TerminalIntentError as error:
            return _recovery_failed(
                status_board,
                event_logging=event_logging,
                reason=f"startup_terminal_intent_{error.operation}_{error.reason}",
            )

    if phases:
        event_logging.emit(_events.TerminalIntentStoreRecovered())
    if intent is None:
        status_board.set_attempt_recovery_terminal_redelivery(False)
        return None
    if status_board.stop_event.is_set():
        return 0
    if not is_terminal_command(intent.command):
        return _recovery_failed(
            status_board,
            event_logging=event_logging,
            reason="startup_terminal_intent_command_type",
        )

    event_logging.emit(
        _events.TerminalIntentRecovered(
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
        )
    )
    status_board.set_attempt_recovery_terminal_redelivery(True)
    callbacks = _TerminalRetryCallbacks(
        status_board=status_board,
        stop_event=status_board.stop_event,
        pace=pace,
        retry_interval=retry_interval,
        event_logging=event_logging,
    )
    try:
        outcome = await _terminal_delivery.deliver_retained_terminal_intent(
            intent,
            event_logging=event_logging,
            terminal_intents=terminal_intents,
            provider_client=provider_client,
            prior_delivery_commit_possible=True,
            wait_before_redelivery=callbacks.wait_before_redelivery,
            wait_before_retirement_retry=callbacks.wait_before_retirement_retry,
        )
    except _StartupRecoveryCutoff:
        return 1
    except _run_outcome.FatalRunError as error:
        return await _interpret_terminal_failure(
            error,
            intent=intent,
            command=intent.command,
            provider_attempt_key=intent.provider_attempt_key,
            job_ref=intent.job_ref,
            terminal_intents=terminal_intents,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            event_logging=event_logging,
        )
    if (
        startup_cleanup
        and type(outcome) is _run_outcome.FailReconciliationNeeded
        and outcome.reason
        is _run_outcome.TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT
    ):
        return await _resolve_cleanup_conflict(
            intent,
            outcome,
            provider_client=provider_client,
            terminal_intents=terminal_intents,
            status_board=status_board,
            stop_event=status_board.stop_event,
            pace=pace,
            retry_interval=retry_interval,
            event_logging=event_logging,
            callbacks=callbacks,
            report_unavailable=report_unavailable,
            report_recovered=report_recovered,
        )
    if _run_outcome.is_reconciliation_evidence(outcome):
        return await _hold_reconciliation(
            outcome,
            status_board=status_board,
            event_logging=event_logging,
        )
    if not _run_outcome.is_authoritative_terminal_outcome(outcome):
        raise _run_outcome.FatalRunError("startup_terminal_recovery_outcome")
    event_logging.emit(
        _events.TerminalIntentRetired(
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=intent.command.execution_attempt_ref,
        )
    )
    status_board.set_attempt_recovery_terminal_redelivery(False)
    return None


async def _interpret_terminal_failure(
    error: _run_outcome.FatalRunError,
    *,
    intent: TerminalIntent | None,
    command: TerminalCommand,
    provider_attempt_key: str,
    job_ref: str,
    terminal_intents: TerminalIntentRuntimeStore,
    status_board: ProviderAttemptRecoveryStatusBoard,
    forced_shutdown: asyncio.Event,
    event_logging: ProviderEventLogging,
) -> int:
    retained = intent
    if retained is None:
        try:
            candidate = terminal_intents.load()
        except TerminalIntentError:
            candidate = None
        if (
            type(candidate) is TerminalIntent
            and candidate.provider_attempt_key == provider_attempt_key
            and candidate.job_ref == job_ref
            and candidate.command == command
        ):
            retained = candidate
    if (
        retained is not None
        and forced_shutdown.is_set()
        and _terminal_delivery.terminal_intent_matches_replayable_reconciliation(
            retained,
            error.reconciliation,
            job_ref=job_ref,
        )
    ):
        return 1
    if error.reconciliation is None:
        return _recovery_failed(
            status_board,
            event_logging=event_logging,
            reason=error.reason,
        )
    return await _hold_reconciliation(
        error.reconciliation,
        status_board=status_board,
        event_logging=event_logging,
    )


async def _hold_reconciliation(
    evidence: _run_outcome.ReconciliationEvidence,
    *,
    status_board: ProviderAttemptRecoveryStatusBoard,
    event_logging: ProviderEventLogging,
) -> int:
    event_logging.emit(_process_reconciliation_event(evidence))
    status_board.publish_attempt_recovery_reconciliation()
    await status_board.stop_event.wait()
    return 1


def _process_reconciliation_event(
    evidence: _run_outcome.ReconciliationEvidence,
) -> _events.ReconciliationRequired:
    if type(evidence) in {
        _run_outcome.CompleteReconciliationNeeded,
        _run_outcome.FailReconciliationNeeded,
    }:
        return _events.ReconciliationRequired(
            provider_attempt_key=evidence.provider_attempt_key,
            reconciliation_stage=(
                "complete"
                if type(evidence) is _run_outcome.CompleteReconciliationNeeded
                else "fail"
            ),
            reconciliation_evidence="required",
            execution_attempt_ref=evidence.execution_attempt_ref,
            terminal_command_sha256=evidence.terminal_command_sha256,
            reconciliation_reason=evidence.reason.value,
            protocol_failure_reason=evidence.protocol_failure_reason,
        )
    if type(evidence) in {
        _run_outcome.InvalidCompleteResponseEvidence,
        _run_outcome.DriftingCompleteResponseEvidence,
        _run_outcome.InvalidFailResponseEvidence,
        _run_outcome.DriftingFailResponseEvidence,
    }:
        complete = type(evidence) in {
            _run_outcome.InvalidCompleteResponseEvidence,
            _run_outcome.DriftingCompleteResponseEvidence,
        }
        return _events.ReconciliationRequired(
            provider_attempt_key=evidence.provider_attempt_key,
            reconciliation_stage="complete" if complete else "fail",
            reconciliation_evidence=(
                "invalid_response"
                if type(evidence)
                in {
                    _run_outcome.InvalidCompleteResponseEvidence,
                    _run_outcome.InvalidFailResponseEvidence,
                }
                else "drifting_response"
            ),
            execution_attempt_ref=evidence.execution_attempt_ref,
            terminal_command_sha256=evidence.terminal_command_sha256,
            reconciliation_reason=evidence.reason,
        )
    raise _run_outcome.FatalRunError("startup_attempt_reconciliation_type")


def _recovery_failed(
    status_board: ProviderAttemptRecoveryStatusBoard,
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
