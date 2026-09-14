"""Reconcile abandoned provider Attempts without gating normal lane work.

Inventory discovers candidates. A current point read is the authority for
whether an unclaimed Attempt may be failed, so stale inventory never authorizes
a mutation by itself.
"""

from __future__ import annotations

from magnet_provider.terminal_outbox import DurableTerminalClient
from magnet_provider.terminal_reconciliation import reconcile_terminal_command

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast, Protocol

from magnet_provider.attempt_outcome import (
    FailResponseDrift,
    InvalidFailResponse,
    PreparedAttemptFail,
    parse_attempt_fail_response,
    prepare_attempt_fail,
)
from magnet_provider.attempt_read import (
    AttemptReadError,
    AttemptSnapshot,
    parse_attempt_read_response,
)
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    InProgressExecutionAttempt,
    MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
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
    ProviderAttemptReconciliationPolicy,
)
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.provider_status import (
    ProviderAttemptReconciliationStatusBoard,
    require_provider_attempt_reconciliation_status_board,
)
from magnet_provider.run_outcome import FatalRunError


_FAILURE_CODE = "provider_execution_interrupted"
_FAILURE_MESSAGE = (
    "The provider process was interrupted before this execution completed. "
    "This Attempt will not resume automatically. Ask the provider operator to "
    "investigate using this Attempt's reference."
)


class _ReconciliationStopped(Exception):
    """Unwind nested retries after the shared stop authority decides to stop."""

    pass


class ProviderAttemptRecoveryClient(
    ProviderExecutionAttemptInventoryClient,
    _provider_protocol.ProviderAttemptReadClient,
    Protocol,
):
    """Server A capabilities required by continual Attempt reconciliation."""

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> _provider_protocol.TerminalDeliveryOutcome: ...


def require_provider_attempt_recovery_client(
    value: object,
    /,
) -> ProviderAttemptRecoveryClient:
    require_provider_execution_attempt_inventory_client(value)
    _provider_protocol.require_provider_attempt_read_client(value)
    if not callable(getattr(value, "fail_attempt", None)):
        raise TypeError("provider Attempt reconciliation fail port is invalid")
    return cast(ProviderAttemptRecoveryClient, value)


@dataclass(slots=True, eq=False)
class ProviderAttemptOwnership:
    """Exclude reconciliation from Attempts owned by this event-loop process.

    Claim and release contain no await point, so one shared instance serializes
    lane and reconciliation ownership without a lock or persisted runtime ID.
    """

    retained: Callable[[str], bool] = field(default=lambda _key: False, repr=False)
    _claimed: set[str] = field(init=False, default_factory=set, repr=False)

    def claim(self, provider_attempt_key: str, /) -> bool:
        if provider_attempt_key in self._claimed:
            return False
        self._claimed.add(provider_attempt_key)
        return True

    def release(self, provider_attempt_key: str, /) -> None:
        if not self.retained(provider_attempt_key):
            self._claimed.remove(provider_attempt_key)


async def reconcile_provider_attempts(
    pace: ProviderPace,
    /,
    *,
    policy: ProviderAttemptReconciliationPolicy,
    attempt_ownership: ProviderAttemptOwnership,
    provider_client: ProviderAttemptRecoveryClient,
    status_board: ProviderAttemptReconciliationStatusBoard,
) -> int:
    """Discover, revalidate, and fail abandoned Attempts until graceful stop.

    Temporary inventory, point-read, and fail outages affect reconciliation
    health only. The process supervisor runs lanes beside this campaign.
    """

    provider_client = require_provider_attempt_recovery_client(provider_client)
    status_board = require_provider_attempt_reconciliation_status_board(status_board)
    pace = require_provider_pace(pace)
    stop_event = status_board.stop_event
    unavailable_operations: set[str] = set()

    def report_unavailable(operation: str) -> None:
        if operation not in unavailable_operations:
            ProviderEventLogging.load().emit(
                _events.ProviderAttemptReconciliationUnavailable(operation=operation)
            )
            unavailable_operations.add(operation)
        status_board.set_attempt_reconciliation_server_available(False)

    def report_recovered(operation: str) -> None:
        if operation in unavailable_operations:
            ProviderEventLogging.load().emit(
                _events.ProviderAttemptReconciliationRecovered(operation=operation)
            )
            unavailable_operations.remove(operation)
        if not unavailable_operations:
            status_board.set_attempt_reconciliation_server_available(True)

    try:
        while not stop_event.is_set():
            cursor: str | None = None
            seen_attempt_keys: set[str] = set()
            while True:
                page = await _inventory_page(
                    cursor,
                    provider_client=provider_client,
                    stop_event=stop_event,
                    pace=pace,
                    retry_interval=policy.poll_interval_seconds,
                    report_unavailable=report_unavailable,
                    report_recovered=report_recovered,
                )
                if stop_event.is_set():
                    raise _ReconciliationStopped
                for item in page.attempts:
                    if stop_event.is_set():
                        raise _ReconciliationStopped
                    if item.provider_attempt_key in seen_attempt_keys:
                        continue
                    if not attempt_ownership.claim(item.provider_attempt_key):
                        continue
                    seen_attempt_keys.add(item.provider_attempt_key)
                    try:
                        await _reconcile_candidate(
                            item,
                            provider_client=provider_client,
                            stop_event=stop_event,
                            pace=pace,
                            retry_interval=policy.poll_interval_seconds,
                            report_unavailable=report_unavailable,
                            report_recovered=report_recovered,
                        )
                    finally:
                        attempt_ownership.release(item.provider_attempt_key)
                cursor = page.next_cursor
                if cursor is None:
                    break
            if await call_provider_pace(
                pace,
                stop_event,
                policy.poll_interval_seconds,
            ):
                raise _ReconciliationStopped
    except _ReconciliationStopped:
        return 0
    return 0


async def _inventory_page(
    cursor: str | None,
    *,
    provider_client: ProviderAttemptRecoveryClient,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> ExecutionAttemptInventoryPage:
    while not stop_event.is_set():
        page = await provider_client.read_execution_attempt_inventory_page(
            limit=MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
            cursor=cursor,
        )
        if type(page) is ExecutionAttemptInventoryUnavailable:
            report_unavailable("inventory")
            if await call_provider_pace(pace, stop_event, retry_interval):
                raise _ReconciliationStopped
            continue
        if type(page) is _provider_protocol.ProviderProtocolFailure:
            raise FatalRunError(
                f"attempt_reconciliation_inventory:{page.reason.value}"
            )
        if type(page) is not ExecutionAttemptInventoryPage:
            raise FatalRunError("attempt_reconciliation_inventory_result")
        report_recovered("inventory")
        return page
    raise _ReconciliationStopped


async def _reconcile_candidate(
    item: InProgressExecutionAttempt,
    *,
    provider_client: ProviderAttemptRecoveryClient,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> None:
    snapshot = await _read_current_attempt(
        item,
        provider_client=provider_client,
        stop_event=stop_event,
        pace=pace,
        retry_interval=retry_interval,
        report_unavailable=report_unavailable,
        report_recovered=report_recovered,
    )
    if snapshot is None or snapshot.attempt_state != "in_progress":
        return None
    if stop_event.is_set():
        raise _ReconciliationStopped
    command = prepare_attempt_fail(
        execution_attempt_ref=item.execution_attempt_ref,
        failure_code=_FAILURE_CODE,
        failure_message=_FAILURE_MESSAGE,
    )
    return await _fail_abandoned_attempt(
        item,
        command,
        provider_client=provider_client,
        stop_event=stop_event,
        pace=pace,
        retry_interval=retry_interval,
        report_unavailable=report_unavailable,
        report_recovered=report_recovered,
    )


async def _read_current_attempt(
    item: InProgressExecutionAttempt,
    *,
    provider_client: ProviderAttemptRecoveryClient,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> AttemptSnapshot | None:
    while not stop_event.is_set():
        outcome = await provider_client.read_execution_attempt(
            item.execution_attempt_ref
        )
        if type(outcome) is _provider_protocol.ExecutionAttemptReadUnavailable:
            report_unavailable("attempt_read")
            if await call_provider_pace(pace, stop_event, retry_interval):
                raise _ReconciliationStopped
            continue
        if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
            report_recovered("attempt_read")
            return None
        if type(outcome) is _provider_protocol.ProviderProtocolFailure:
            raise FatalRunError(
                f"attempt_reconciliation_read:{outcome.reason.value}"
            )
        if type(outcome) is not bytes:
            raise FatalRunError("attempt_reconciliation_read_result")
        try:
            snapshot = parse_attempt_read_response(
                outcome,
                expected_execution_attempt_ref=item.execution_attempt_ref,
                expected_job_ref=item.job_ref,
            )
        except AttemptReadError as error:
            raise FatalRunError(
                f"attempt_reconciliation_read:{error.reason}"
            ) from None
        report_recovered("attempt_read")
        return snapshot
    raise _ReconciliationStopped


async def _send_abandoned_attempt(
    item: InProgressExecutionAttempt,
    command: PreparedAttemptFail,
    *,
    provider_client: ProviderAttemptRecoveryClient,
    stop_event: asyncio.Event,
    pace: ProviderPace,
    retry_interval: float,
    report_unavailable: Callable[[str], None],
    report_recovered: Callable[[str], None],
) -> None:
    while not stop_event.is_set():
        if type(provider_client) is DurableTerminalClient:
            provider_client.terminal_outbox.begin_send(item.provider_attempt_key)
        outcome = await provider_client.fail_attempt(command)
        if type(provider_client) is DurableTerminalClient:
            provider_client.terminal_outbox.observe_send(item.provider_attempt_key, outcome)
        if type(outcome) is bytes:
            try:
                receipt = parse_attempt_fail_response(outcome, command=command)
            except InvalidFailResponse as error:
                raise FatalRunError(
                    f"attempt_reconciliation_fail:{error.reason}"
                ) from None
            except FailResponseDrift as error:
                raise FatalRunError(
                    f"attempt_reconciliation_fail_drift:{error.reason}"
                ) from None
            if type(provider_client) is DurableTerminalClient:
                provider_client.terminal_outbox.confirm(item.provider_attempt_key, command, outcome)
            ProviderEventLogging.load().emit(
                _events.AttemptFailed(
                    provider_attempt_key=item.provider_attempt_key,
                    execution_attempt_ref=receipt.execution_attempt_ref,
                    failure_code=command.failure_code,
                    committed_at=receipt.committed_at,
                    replayed=receipt.replayed,
                )
            )
            report_recovered("attempt_fail")
            return None
        if type(outcome) is _provider_protocol.ExecutionAttemptNotFound:
            report_recovered("attempt_fail")
            return None
        if type(outcome) is _provider_protocol.ProviderProtocolFailure:
            raise FatalRunError(
                f"attempt_reconciliation_fail:{outcome.reason.value}"
            )
        if type(outcome) is _provider_protocol.ExecutionAttemptConflict:
            if type(provider_client) is DurableTerminalClient:
                async def retry_read():
                    return not await call_provider_pace(pace, stop_event, retry_interval)
                await reconcile_terminal_command(command, provider_attempt_key=item.provider_attempt_key,
                                                 provider_client=provider_client, wait_before_read=retry_read)
                return None
            snapshot = await _read_current_attempt(
                item,
                provider_client=provider_client,
                stop_event=stop_event,
                pace=pace,
                retry_interval=retry_interval,
                report_unavailable=report_unavailable,
                report_recovered=report_recovered,
            )
            if snapshot is None or snapshot.attempt_state != "in_progress":
                report_recovered("attempt_fail")
                return None
            raise FatalRunError("attempt_reconciliation_fail_conflict")
        if type(outcome) is not _provider_protocol.ExecutionAttemptUnavailable:
            raise FatalRunError("attempt_reconciliation_fail_result")
        report_unavailable("attempt_fail")
        if await call_provider_pace(pace, stop_event, retry_interval):
            raise _ReconciliationStopped
        if (
            outcome.commit_certainty
            is _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        ):
            snapshot = await _read_current_attempt(
                item,
                provider_client=provider_client,
                stop_event=stop_event,
                pace=pace,
                retry_interval=retry_interval,
                report_unavailable=report_unavailable,
                report_recovered=report_recovered,
            )
            if snapshot is None or snapshot.attempt_state != "in_progress":
                report_recovered("attempt_fail")
                return None
    raise _ReconciliationStopped


async def _fail_abandoned_attempt(item, command, **kwargs):
    client = kwargs["provider_client"]
    outbox = client.terminal_outbox if type(client) is DurableTerminalClient else None
    if outbox is not None:
        outbox.retain(item.provider_attempt_key, command)
        outbox.bind_job(item.provider_attempt_key, item.job_ref)
    try:
        await _send_abandoned_attempt(item, command, **kwargs)
    except FatalRunError:
        if outbox is not None:
            outbox.hold(item.provider_attempt_key)
        raise
    if outbox is not None and outbox.retains(item.provider_attempt_key):
        outbox.hold(item.provider_attempt_key)
