"""Specify continual Attempt reconciliation from Server A's current facts.

The reconciler may act only after a current point read proves that an Attempt
not claimed by the live process remains in progress. Inventory is discovery,
not authority.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
import unittest
from unittest.mock import Mock, patch

from magnet_provider.attempt_outcome import (
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    PreparedAttemptFail,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    InProgressExecutionAttempt,
    MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
)
import magnet_provider.provider_attempt_recovery as _reconciliation
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_pacing import ProviderPace
from magnet_provider.provider_policy import (
    ProviderAttemptReconciliationPolicy,
)
import magnet_provider.provider_protocol as _protocol
from magnet_provider.provider_status import StatusPublishError


_ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
_SCENARIO_TIMEOUT_SECONDS = 1.0


def _item(
    suffix: str = "b",
    *,
    provider_attempt_key: str = _ATTEMPT_KEY,
) -> InProgressExecutionAttempt:
    return InProgressExecutionAttempt(
        analysis_kind_ref="fixture_analysis",
        execution_attempt_ref="execution_attempt:sha256:" + suffix * 64,
        job_ref=f"job:{suffix}",
        provider_attempt_key=provider_attempt_key,
        started_at=datetime(2026, 8, 10, tzinfo=UTC),
    )


def _indexed_item(index: int) -> InProgressExecutionAttempt:
    fingerprint = f"{index:064x}"
    return InProgressExecutionAttempt(
        analysis_kind_ref="fixture_analysis",
        execution_attempt_ref="execution_attempt:sha256:" + fingerprint,
        job_ref=f"job:{index}",
        provider_attempt_key="magnet-provider.v1:" + fingerprint,
        started_at=datetime(2026, 8, 10, tzinfo=UTC),
    )


def _snapshot(item: InProgressExecutionAttempt, state: str) -> bytes:
    return canonical_json_bytes(
        {
            "execution_attempt_ref": item.execution_attempt_ref,
            "job_ref": item.job_ref,
            "job_state": "open",
            "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
            "state": state,
        }
    )


def _fail_receipt(command: PreparedAttemptFail) -> bytes:
    return canonical_json_bytes(
        {
            "committed_at": "2026-08-10T12:00:03Z",
            "execution_attempt_ref": command.execution_attempt_ref,
            "failure_code": command.failure_code,
            "failure_message": command.failure_message,
            "replayed": False,
            "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
        }
    )


class _Status:
    """Expose status callbacks without retesting their projection.

    These scenarios observe interruption decisions and reconciliation reporting.
    Fatal publication remains forbidden on their resilient paths.
    """

    def __init__(self) -> None:
        self.stop_event = asyncio.Event()
        self.server_availability: list[bool] = []

    def set_attempt_reconciliation_server_available(
        self,
        _available: bool,
        /,
    ) -> None:
        self.server_availability.append(_available)



class _ScriptedAttemptAPI:
    """Supply exact Server A observations independently of reconciliation."""

    def __init__(self) -> None:
        self.inventory: list[object] = []
        self.reads: list[object] = []
        self.failures: list[object] = []
        self.calls: list[tuple[str, object]] = []
        self.inventory_requests: list[tuple[int, str | None]] = []
        self.block_inventory = False
        self.block_read = False
        self.read_started = asyncio.Event()
        self.blocked_fail_started = asyncio.Event()
        self.release_blocked_fail = asyncio.Event()
        self.stop_after_inventory: asyncio.Event | None = None
        self.stop_after_read: asyncio.Event | None = None

    async def read_execution_attempt_inventory_page(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> object:
        self.calls.append(("inventory", cursor))
        self.inventory_requests.append((limit, cursor))
        if self.block_inventory:
            await asyncio.Event().wait()
        result = self.inventory.pop(0)
        if self.stop_after_inventory is not None:
            self.stop_after_inventory.set()
        return result

    async def read_execution_attempt(self, execution_attempt_ref: str, /) -> object:
        self.calls.append(("read", execution_attempt_ref))
        self.read_started.set()
        if self.block_read:
            await asyncio.Event().wait()
        if self.stop_after_read is not None:
            self.stop_after_read.set()
        return self.reads.pop(0)

    async def complete_attempt(self, _command: object, /) -> object:
        raise AssertionError("reconciliation must never complete an Attempt")

    async def fail_attempt(self, command: PreparedAttemptFail, /) -> object:
        self.calls.append(("fail", command))
        outcome = self.failures.pop(0)
        if outcome == "blocked_receipt":
            self.blocked_fail_started.set()
            await self.release_blocked_fail.wait()
            outcome = "receipt"
        return _fail_receipt(command) if outcome == "receipt" else outcome


class ProviderAttemptReconciliationBehaviorTests(
    unittest.IsolatedAsyncioTestCase
):
    async def test_candidate_is_revalidated_before_interruption(self) -> None:
        item = _item()
        for observed, expected_failures in (
            ("in_progress", 1),
            ("succeeded", 0),
            ("failed", 0),
            ("expired", 0),
            (_protocol.ExecutionAttemptNotFound(), 0),
        ):
            with self.subTest(observed=observed):
                api = _ScriptedAttemptAPI()
                api.inventory = [
                    ExecutionAttemptInventoryPage(
                        attempts=(item,), next_cursor=None
                    )
                ]
                api.reads = [
                    _snapshot(item, observed)
                    if type(observed) is str
                    else observed
                ]
                api.failures = ["receipt"]
                await _run_one_sweep(api)
                self.assertEqual(_calls(api, "fail"), expected_failures)
                if observed == "in_progress":
                    operations = [name for name, _value in api.calls]
                    self.assertLess(
                        operations.index("inventory"),
                        operations.index("read"),
                    )
                    self.assertLess(
                        operations.index("read"),
                        operations.index("fail"),
                    )
                    command = _values(api, "fail")[0]
                    self.assertEqual(
                        command.execution_attempt_ref,
                        item.execution_attempt_ref,
                    )
                    _assert_interruption_command(command)

    async def test_attempt_read_outage_never_causes_blind_interruption(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [
            _protocol.ExecutionAttemptReadUnavailable(),
            _snapshot(item, "succeeded"),
        ]
        status = _Status()

        pace_calls = 0

        async def pace(_interrupt: object, _interval: float) -> bool:
            nonlocal pace_calls
            pace_calls += 1
            api.calls.append(("pace", pace_calls))
            return pace_calls == 2

        await _run(api, status=status, pace=pace)

        self.assertEqual(_calls(api, "read"), 2)
        self.assertEqual(_calls(api, "fail"), 0)
        operations = [name for name, _value in api.calls]
        read_positions = [
            index for index, name in enumerate(operations) if name == "read"
        ]
        self.assertIn(
            "pace",
            operations[read_positions[0] + 1 : read_positions[1]],
        )

    async def test_inventory_outage_is_reported_once_until_recovery(self) -> None:
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryUnavailable(),
            ExecutionAttemptInventoryUnavailable(),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        status = _Status()
        event_logging = Mock(spec=ProviderEventLogging)
        pace_calls = 0

        async def pace(interrupt: object, interval: float) -> bool:
            nonlocal pace_calls
            self.assertIs(interrupt, status.stop_event)
            self.assertEqual(interval, 12)
            pace_calls += 1
            return pace_calls == 3

        result = await _run(
            api,
            status=status,
            pace=pace,
            event_logging=event_logging,
        )

        self.assertEqual(result, 0)
        self.assertEqual(_calls(api, "inventory"), 3)
        self.assertEqual(status.server_availability, [False, False, True])
        self.assertEqual(
            [call.args[0] for call in event_logging.emit.call_args_list],
            [
                _events.ProviderAttemptReconciliationUnavailable(
                    operation="inventory"
                ),
                _events.ProviderAttemptReconciliationRecovered(
                    operation="inventory"
                ),
            ],
        )

    async def test_uncertain_failure_is_resolved_from_current_api_state(
        self,
    ) -> None:
        item = _item()
        for later_observation, expected_failures in (
            ("succeeded", 1),
            ("expired", 1),
            (_protocol.ExecutionAttemptNotFound(), 1),
            ("in_progress", 2),
        ):
            with self.subTest(later_observation=later_observation):
                api = _ScriptedAttemptAPI()
                api.inventory = [
                    ExecutionAttemptInventoryPage(
                        attempts=(item,), next_cursor=None
                    )
                ]
                api.reads = [
                    _snapshot(item, "in_progress"),
                    _snapshot(item, later_observation)
                    if type(later_observation) is str
                    else later_observation,
                ]
                api.failures = [
                    _protocol.ExecutionAttemptUnavailable(
                        _protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                    ),
                    "receipt",
                ]
                status = _Status()
                pace_calls = 0

                async def pace(_interrupt: object, _interval: float) -> bool:
                    nonlocal pace_calls
                    pace_calls += 1
                    api.calls.append(("pace", pace_calls))
                    return pace_calls == 2

                await _run(api, status=status, pace=pace)
                self.assertEqual(_calls(api, "fail"), expected_failures)
                operations = [name for name, _value in api.calls]
                first_fail = operations.index("fail")
                read_positions = [
                    index
                    for index, name in enumerate(operations)
                    if name == "read"
                ]
                confirming_read = read_positions[1]
                self.assertIn(
                    "pace",
                    operations[first_fail + 1 : confirming_read],
                )
                if later_observation == "in_progress":
                    second_fail = operations.index("fail", first_fail + 1)
                    self.assertLess(confirming_read, second_fail)
                commands = _values(api, "fail")
                for command in commands:
                    _assert_interruption_command(command)
                self.assertTrue(
                    all(
                        command.execution_attempt_ref
                        == item.execution_attempt_ref
                        for command in commands
                    )
                )
                if len(commands) == 2:
                    self.assertEqual(commands[0], commands[1])
                if later_observation != "in_progress":
                    self.assertEqual(status.server_availability[-1], True)

    async def test_failure_conflict_confirmed_expired_is_resolved(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [
            _snapshot(item, "in_progress"),
            _snapshot(item, "expired"),
        ]
        api.failures = [_protocol.ExecutionAttemptConflict()]

        await _run_one_sweep(api)

        self.assertEqual(_calls(api, "fail"), 1)
        self.assertEqual(_calls(api, "read"), 2)

    async def test_still_in_progress_does_not_announce_fail_recovery(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [
            _snapshot(item, "in_progress"),
            _snapshot(item, "in_progress"),
        ]
        api.failures = [
            _protocol.ExecutionAttemptUnavailable(
                _protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
            "blocked_receipt",
        ]
        status = _Status()
        event_logging = Mock(spec=ProviderEventLogging)
        pace_calls = 0

        async def pace(_interrupt: object, _interval: float) -> bool:
            nonlocal pace_calls
            pace_calls += 1
            return pace_calls == 2

        task = asyncio.create_task(
            _run(
                api,
                status=status,
                pace=pace,
                event_logging=event_logging,
            )
        )
        await _wait_until(api.blocked_fail_started.is_set, task=task)

        self.assertIs(status.server_availability[-1], False)
        self.assertNotIn(
            _events.ProviderAttemptReconciliationRecovered(
                operation="attempt_fail"
            ),
            [call.args[0] for call in event_logging.emit.call_args_list],
        )

        api.release_blocked_fail.set()
        self.assertEqual(await task, 0)
        self.assertIs(status.server_availability[-1], True)
        self.assertEqual(
            event_logging.emit.call_args_list[-1].args[0],
            _events.ProviderAttemptReconciliationRecovered(
                operation="attempt_fail"
            ),
        )

    async def test_committed_failure_precedes_recovery_status_failure(
        self,
    ) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [_snapshot(item, "in_progress")]
        api.failures = [
            _protocol.ExecutionAttemptUnavailable(
                _protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
            ),
            "receipt",
        ]
        effects: list[object] = []
        status = _Status()

        def publish_availability(available: bool) -> None:
            effects.append(("status", available))
            if available and ("status", False) in effects:
                raise StatusPublishError()

        status.set_attempt_reconciliation_server_available = Mock(
            side_effect=publish_availability
        )
        event_logging = Mock(spec=ProviderEventLogging)
        event_logging.emit.side_effect = effects.append

        with self.assertRaises(StatusPublishError):
            await _run(
                api,
                status=status,
                event_logging=event_logging,
            )

        attempt_failed = next(
            effect
            for effect in effects
            if type(effect) is _events.AttemptFailed
        )
        recovered = _events.ProviderAttemptReconciliationRecovered(
            operation="attempt_fail"
        )
        self.assertLess(effects.index(attempt_failed), effects.index(recovered))
        self.assertLess(effects.index(recovered), len(effects) - 1)
        self.assertEqual(effects[-1], ("status", True))

    async def test_stop_after_inventory_prevents_candidate_work(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        status = _Status()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.stop_after_inventory = status.stop_event

        result = await _run(api, status=status)

        self.assertEqual(result, 0)
        self.assertEqual(_calls(api, "read"), 0)
        self.assertEqual(_calls(api, "fail"), 0)

    async def test_stop_after_point_read_prevents_failure_mutation(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        status = _Status()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [_snapshot(item, "in_progress")]
        api.stop_after_read = status.stop_event
        ownership = _reconciliation.ProviderAttemptOwnership()

        result = await _run(api, status=status, ownership=ownership)

        self.assertEqual(result, 0)
        self.assertEqual(_calls(api, "read"), 1)
        self.assertEqual(_calls(api, "fail"), 0)
        self.assertTrue(ownership.claim(_ATTEMPT_KEY))
        ownership.release(_ATTEMPT_KEY)

    async def test_stop_after_uncertain_fail_prevents_resend(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        status = _Status()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [_snapshot(item, "in_progress")]
        api.failures = [
            _protocol.ExecutionAttemptUnavailable(
                _protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            )
        ]
        ownership = _reconciliation.ProviderAttemptOwnership()

        async def pace(_interrupt: object, _interval: float) -> bool:
            status.stop_event.set()
            return True

        result = await _run(
            api,
            status=status,
            pace=pace,
            ownership=ownership,
        )

        self.assertEqual(result, 0)
        self.assertEqual(_calls(api, "fail"), 1)
        self.assertEqual(_calls(api, "read"), 1)
        self.assertTrue(ownership.claim(_ATTEMPT_KEY))
        ownership.release(_ATTEMPT_KEY)

    async def test_all_paginated_abandoned_attempts_are_cleaned(self) -> None:
        attempts = tuple(
            _indexed_item(index)
            for index in range(1, MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS + 2)
        )
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(
                attempts=attempts[:MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS],
                next_cursor="YQ",
            ),
            ExecutionAttemptInventoryPage(
                attempts=attempts[MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS:],
                next_cursor=None,
            ),
        ]
        api.reads = [_snapshot(item, "in_progress") for item in attempts]
        api.failures = ["receipt"] * len(attempts)

        await _run_one_sweep(api)

        self.assertEqual(
            [command.execution_attempt_ref for command in _values(api, "fail")],
            [item.execution_attempt_ref for item in attempts],
        )
        self.assertEqual(
            api.inventory_requests,
            [
                (MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS, None),
                (MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS, "YQ"),
            ],
        )

    async def test_overlapping_pages_consider_one_attempt_once_per_sweep(
        self,
    ) -> None:
        items = tuple(
            _indexed_item(index)
            for index in range(MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS)
        )
        repeated = items[0]
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=items, next_cursor="YQ"),
            ExecutionAttemptInventoryPage(
                attempts=(repeated,),
                next_cursor=None,
            ),
        ]
        api.reads = [_snapshot(item, "in_progress") for item in items]
        api.failures = ["receipt"] * len(items)
        event_logging = Mock(spec=ProviderEventLogging)

        async def stop_after_sweep(
            _interrupt: object,
            _interval: float,
        ) -> bool:
            return True

        result = await _run(
            api,
            pace=stop_after_sweep,
            event_logging=event_logging,
        )

        self.assertEqual(result, 0)
        self.assertEqual(_calls(api, "read"), len(items))
        commands = _values(api, "fail")
        self.assertEqual(len(commands), len(items))
        self.assertEqual(
            sum(
                command.execution_attempt_ref
                == repeated.execution_attempt_ref
                for command in commands
            ),
            1,
        )
        self.assertEqual(
            sum(
                type(call.args[0]) is _events.AttemptFailed
                for call in event_logging.emit.call_args_list
            ),
            len(items),
        )

    async def test_graceful_shutdown_stops_future_reconciliation(self) -> None:
        api = _ScriptedAttemptAPI()
        status = _Status()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None)
        ]
        pacing = asyncio.Event()

        async def pace(_interrupt: object, _interval: float) -> bool:
            pacing.set()
            await status.stop_event.wait()
            return True

        task = asyncio.create_task(_run(api, status=status, pace=pace))
        await _wait_until(pacing.is_set, task=task)
        status.stop_event.set()

        self.assertEqual(await task, 0)
        self.assertEqual(_calls(api, "inventory"), 1)

    async def test_cancellation_interrupts_reconciliation(self) -> None:
        api = _ScriptedAttemptAPI()
        api.block_inventory = True
        task = asyncio.create_task(_run(api))
        await _wait_until(
            lambda: _calls(api, "inventory") == 1,
            task=task,
        )

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        calls_after_cancellation = list(api.calls)
        await asyncio.sleep(0)
        self.assertEqual(api.calls, calls_after_cancellation)
        self.assertEqual(_calls(api, "fail"), 0)

    async def test_cancellation_releases_candidate_ownership(self) -> None:
        item = _item()
        api = _ScriptedAttemptAPI()
        api.inventory = [
            ExecutionAttemptInventoryPage(attempts=(item,), next_cursor=None)
        ]
        api.reads = [_snapshot(item, "in_progress")]
        api.block_read = True
        ownership = _reconciliation.ProviderAttemptOwnership()
        task = asyncio.create_task(_run(api, ownership=ownership))
        await _wait_until(api.read_started.is_set, task=task)
        self.assertFalse(ownership.claim(_ATTEMPT_KEY))

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertTrue(ownership.claim(_ATTEMPT_KEY))
        ownership.release(_ATTEMPT_KEY)


async def _run_one_sweep(api: _ScriptedAttemptAPI) -> int:
    status = _Status()

    async def pace(_interrupt: object, _interval: float) -> bool:
        return True

    return await _run(api, status=status, pace=pace)


async def _run(
    api: _ScriptedAttemptAPI,
    *,
    status: _Status | None = None,
    pace: ProviderPace | None = None,
    ownership: _reconciliation.ProviderAttemptOwnership | None = None,
    event_logging: Mock | None = None,
) -> int:
    """Invoke the desired campaign with one process-local ownership authority."""

    status = _Status() if status is None else status
    ownership = (
        _reconciliation.ProviderAttemptOwnership()
        if ownership is None
        else ownership
    )
    if pace is None:
        async def pace(_interrupt: object, _interval: float) -> bool:
            return False

    event_logging = (
        Mock(spec=ProviderEventLogging)
        if event_logging is None
        else event_logging
    )
    with patch.object(
        ProviderEventLogging,
        "load",
        return_value=event_logging,
    ):
        return await _reconciliation.reconcile_provider_attempts(
            pace,
            policy=ProviderAttemptReconciliationPolicy(
                poll_interval_seconds=12,
            ),
            attempt_ownership=ownership,
            provider_client=api,
            status_board=status,
        )


def _calls(api: _ScriptedAttemptAPI, operation: str) -> int:
    return sum(name == operation for name, _value in api.calls)


def _values(api: _ScriptedAttemptAPI, operation: str) -> list[object]:
    return [value for name, value in api.calls if name == operation]


def _assert_interruption_command(command: PreparedAttemptFail) -> None:
    if command.failure_code != "provider_execution_interrupted":
        raise AssertionError("reconciliation used the wrong failure code")
    if command.failure_message != (
        "The provider process was interrupted before this execution completed. "
        "This Attempt will not resume automatically. Ask the provider operator to "
        "investigate using this Attempt's reference."
    ):
        raise AssertionError("reconciliation used the wrong failure message")


async def _wait_until(
    predicate: Callable[[], bool],
    *,
    task: asyncio.Task[int] | None = None,
) -> None:
    deadline = asyncio.get_running_loop().time() + _SCENARIO_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        if task is not None and task.done():
            await task
        await asyncio.sleep(0)
    raise AssertionError("scenario did not reach its expected state")
