"""Prove process startup recovery of API-owned interrupted Attempts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch
import unittest

import magnet_provider.provider_attempt_recovery as recovery
from magnet_provider.attempt_outcome import (
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    AttemptFailReceipt,
    prepare_attempt_fail,
)
from magnet_provider.attempt_read import (
    ATTEMPT_READ_RESPONSE_SCHEMA_ID,
    AttemptReadError,
    AttemptSnapshot,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    InProgressExecutionAttempt,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import (
    FatalRun,
    ReconciliationRequired,
    StartupAttemptRecoveryTerminalObserved,
    StartupAttemptRecoveryRecovered,
    StartupAttemptRecoveryUnavailable,
    TerminalIntentRecovered,
    render_provider_event,
)
from magnet_provider.provider_policy import (
    StartupAttemptRecoveryDisposition,
    StartupAttemptRecoveryPolicy,
)
from magnet_provider.provider_pacing import ProviderPacingError
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.run_outcome import (
    CompleteReconciliationNeeded,
    FailReconciliationNeeded,
    TerminalReconciliationReason,
)
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentUnavailable,
)


_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
_ITEM = InProgressExecutionAttempt(
    analysis_kind_ref="fixture_analysis",
    execution_attempt_ref=_ATTEMPT_REF,
    job_ref="job:test",
    provider_attempt_key=_ATTEMPT_KEY,
    started_at=datetime(2026, 1, 1, tzinfo=UTC),
)


def _policy() -> StartupAttemptRecoveryPolicy:
    return StartupAttemptRecoveryPolicy(
        disposition=StartupAttemptRecoveryDisposition.FAIL_INTERRUPTED,
        retry_interval_seconds=12,
    )


def _receipt() -> AttemptFailReceipt:
    return AttemptFailReceipt(
        execution_attempt_ref=_ATTEMPT_REF,
        committed_at=datetime(2026, 1, 2, tzinfo=UTC),
        replayed=False,
    )


def _intent() -> TerminalIntent:
    return TerminalIntent(
        server_a_origin="https://api.example.test",
        provider_http_contract_id=PROVIDER_HTTP_CONTRACT_ID,
        provider_ref="provider:test",
        provider_attempt_key=_ATTEMPT_KEY,
        job_ref="job:test",
        command=prepare_attempt_fail(
            execution_attempt_ref=_ATTEMPT_REF,
            failure_code="provider_execution_interrupted",
            failure_message="Interrupted.",
        ),
    )


def _attempt_read_response(
    attempt_state: str,
    *,
    execution_attempt_ref: str = _ATTEMPT_REF,
    job_ref: str = "job:test",
) -> bytes:
    return canonical_json_bytes(
        {
            "execution_attempt_ref": execution_attempt_ref,
            "job_ref": job_ref,
            "job_state": "open",
            "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
            "state": attempt_state,
        }
    )


def _fail_response(intent: TerminalIntent, *, replayed: bool) -> bytes:
    command = intent.command
    return canonical_json_bytes(
        {
            "committed_at": "2026-01-02T00:00:00Z",
            "execution_attempt_ref": command.execution_attempt_ref,
            "failure_code": command.failure_code,
            "failure_message": command.failure_message,
            "replayed": replayed,
            "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
        }
    )


class _Store:
    def __init__(self, intent: TerminalIntent | None = None) -> None:
        self.intent = intent
        self.calls: list[str] = []

    def acquire_runtime_ownership(self) -> None:
        self.calls.append("claim")

    def load(self) -> TerminalIntent | None:
        self.calls.append("load")
        return self.intent

    def retain(self, **_arguments: object) -> TerminalIntent:
        self.calls.append("retain")
        intent = TerminalIntent(
            server_a_origin="https://api.example.test",
            provider_http_contract_id=PROVIDER_HTTP_CONTRACT_ID,
            provider_ref="provider:test",
            provider_attempt_key=_arguments["provider_attempt_key"],
            job_ref=_arguments["job_ref"],
            command=_arguments["command"],
        )
        if self.intent is not None and self.intent != intent:
            raise AssertionError("test terminal slot is occupied")
        self.intent = intent
        return intent

    def clear(self, intent: TerminalIntent, /) -> None:
        self.calls.append("clear")
        if self.intent != intent:
            raise AssertionError("test terminal intent does not match")
        self.intent = None

    def close(self) -> None:
        self.calls.append("close")


class _Client:
    def __init__(self) -> None:
        self.inventory: list[object] = [
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None)
        ]
        self.reads: list[object] = []
        self.failures: list[object] = []
        self.calls: list[tuple[str, object]] = []

    async def read_execution_attempt_inventory_page(
        self, *, limit: int, cursor: str | None
    ) -> object:
        self.calls.append(("inventory", (limit, cursor)))
        return self.inventory.pop(0)

    async def read_execution_attempt(self, execution_attempt_ref: str, /) -> object:
        self.calls.append(("read", execution_attempt_ref))
        return self.reads.pop(0)

    async def complete_attempt(self, _command: object, /) -> object:
        raise AssertionError("complete was not expected")

    async def fail_attempt(self, command: object, /) -> object:
        self.calls.append(("fail", command))
        return self.failures.pop(0)


class _Status:
    def __init__(self) -> None:
        self.stop_event = asyncio.Event()
        self.calls: list[tuple[str, object]] = []

    def set_attempt_recovery_server_available(self, available: bool, /) -> None:
        self.calls.append(("server", available))

    def set_attempt_recovery_terminal_redelivery(self, active: bool, /) -> None:
        self.calls.append(("terminal", active))

    def publish_attempt_recovery_reconciliation(self) -> None:
        self.calls.append(("reconciliation", None))
        self.stop_event.set()

    def publish_fatal(self) -> None:
        self.calls.append(("fatal", None))


async def _recover(
    *,
    store: object | None = None,
    receipt_only_stores: tuple[object, ...] = (),
    client: object | None = None,
    status: object | None = None,
    forced: object | None = None,
    pace: object | None = None,
    policy: object | None = None,
    event_logging: Mock | None = None,
) -> int | None:
    logger = Mock(spec=ProviderEventLogging) if event_logging is None else event_logging
    with patch.object(ProviderEventLogging, "load", return_value=logger):
        return await recovery.recover_interrupted_provider_attempts(
            policy=_policy() if policy is None else policy,
            receipt_only_terminal_intents=receipt_only_stores,
            startup_cleanup_terminal_intents=(
                _Store() if store is None else store
            ),
            provider_client=_Client() if client is None else client,
            status_board=_Status() if status is None else status,
            forced_shutdown=asyncio.Event() if forced is None else forced,
            pace=AsyncMock(return_value=False) if pace is None else pace,
        )


class ProviderAttemptRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_validates_every_input_before_effects(self) -> None:
        store = _Store()
        client = _Client()
        status = _Status()
        pace = AsyncMock(return_value=False)
        logger = Mock(spec=ProviderEventLogging)
        arguments: dict[str, object] = {
            "policy": _policy(),
            "receipt_only_terminal_intents": (),
            "startup_cleanup_terminal_intents": store,
            "provider_client": client,
            "status_board": status,
            "forced_shutdown": asyncio.Event(),
            "pace": pace,
        }
        for name in arguments:
            malformed = dict(arguments)
            malformed[name] = object()
            with self.subTest(name=name), patch.object(
                ProviderEventLogging, "load"
            ) as load, self.assertRaises(
                (TypeError, ValueError, ProviderPacingError)
            ):
                await recovery.recover_interrupted_provider_attempts(**malformed)  # type: ignore[arg-type]
            load.assert_not_called()
            self.assertEqual(store.calls, [])
            self.assertEqual(client.calls, [])
            self.assertEqual(status.calls, [])
            pace.assert_not_awaited()

    async def test_preexisting_stop_has_no_store_or_policy_effect(self) -> None:
        store = _Store()
        client = _Client()
        status = _Status()
        status.stop_event.set()
        with patch.object(ProviderEventLogging, "load") as load:
            result = await recovery.recover_interrupted_provider_attempts(
                policy=_policy(),
                receipt_only_terminal_intents=(),
                startup_cleanup_terminal_intents=store,
                provider_client=client,
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
            )
        self.assertEqual(result, 0)
        load.assert_not_called()
        self.assertEqual(store.calls, [])
        self.assertEqual(client.calls, [])

    async def test_process_terminal_slot_is_proven_empty_before_inventory(self) -> None:
        store = _Store()
        client = _Client()
        result = await _recover(store=store, client=client)
        self.assertIsNone(result)
        self.assertEqual(store.calls, ["claim", "load"])
        self.assertEqual(client.calls, [("inventory", (1, None))])

    async def test_retained_slots_are_delivered_in_order_before_inventory(
        self,
    ) -> None:
        retained = _intent()
        orphan = _Store(retained)
        dedicated = _Store()
        client = _Client()
        status = _Status()
        logger = Mock(spec=ProviderEventLogging)
        delivered: list[TerminalIntent] = []

        async def deliver(intent: TerminalIntent, **arguments: object) -> object:
            delivered.append(intent)
            self.assertIs(arguments["terminal_intents"], orphan)
            self.assertIs(arguments["provider_client"], client)
            self.assertIs(arguments["prior_delivery_commit_possible"], True)
            return _receipt()

        with (
            patch.object(ProviderEventLogging, "load", return_value=logger),
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                side_effect=deliver,
            ),
        ):
            result = await recovery.recover_interrupted_provider_attempts(
                policy=_policy(),
                receipt_only_terminal_intents=(orphan,),
                startup_cleanup_terminal_intents=dedicated,
                provider_client=client,
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
            )

        self.assertIsNone(result)
        self.assertEqual(delivered, [retained])
        self.assertEqual(orphan.calls, ["claim", "load"])
        self.assertEqual(dedicated.calls, ["claim", "load"])
        self.assertEqual(client.calls, [("inventory", (1, None))])
        self.assertEqual(
            [type(call.args[0]) for call in logger.emit.call_args_list],
            [TerminalIntentRecovered, recovery._events.TerminalIntentRetired],
        )

    async def test_receipt_only_fail_conflict_does_not_use_cleanup_observation(
        self,
    ) -> None:
        historical = _Store(_intent())
        dedicated = _Store()
        client = _Client()
        status = _Status()
        conflict = FailReconciliationNeeded(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "3" * 64,
            reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
        )
        with (
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                new=AsyncMock(return_value=conflict),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retire_terminal_intent",
                new=AsyncMock(),
            ) as retire,
        ):
            result = await recovery.recover_interrupted_provider_attempts(
                policy=_policy(),
                receipt_only_terminal_intents=(historical,),
                startup_cleanup_terminal_intents=dedicated,
                provider_client=client,
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
            )

        self.assertEqual(result, 1)
        self.assertEqual(client.calls, [])
        retire.assert_not_awaited()
        self.assertEqual(dedicated.calls, [])
        self.assertIn(("reconciliation", None), status.calls)

    async def test_retained_cleanup_replay_receipt_retires_normally(self) -> None:
        retained = _intent()
        dedicated = _Store(retained)
        client = _Client()
        client.failures = [_fail_response(retained, replayed=True)]
        logger = Mock(spec=ProviderEventLogging)

        self.assertIsNone(
            await _recover(
                store=dedicated,
                client=client,
                event_logging=logger,
            )
        )

        self.assertIsNone(dedicated.intent)
        self.assertEqual(dedicated.calls, ["claim", "load", "clear"])
        self.assertEqual(
            [name for name, _value in client.calls],
            ["fail", "inventory"],
        )
        self.assertTrue(
            any(
                type(call.args[0]) is recovery._events.AttemptFailed
                and call.args[0].replayed is True
                for call in logger.emit.call_args_list
            )
        )

    async def test_restarted_cleanup_slot_keeps_terminal_observation_authority(
        self,
    ) -> None:
        retained = _intent()
        dedicated = _Store(retained)
        client = _Client()
        client.failures = [_provider_protocol.ExecutionAttemptConflict()]
        client.reads = [_attempt_read_response("failed")]

        self.assertIsNone(await _recover(store=dedicated, client=client))

        self.assertIsNone(dedicated.intent)
        self.assertEqual(dedicated.calls, ["claim", "load", "clear"])
        self.assertEqual(client.calls[1], ("read", _ATTEMPT_REF))

    async def test_malformed_retained_store_results_fail_before_inventory(
        self,
    ) -> None:
        class InvalidClaim(_Store):
            def acquire_runtime_ownership(self) -> object:
                self.calls.append("claim")
                return object()

        class InvalidLoad(_Store):
            def load(self) -> object:
                self.calls.append("load")
                return object()

        for store, reason in (
            (InvalidClaim(), "startup_terminal_intent_claim_result"),
            (InvalidLoad(), "startup_terminal_intent_load_result"),
        ):
            with self.subTest(reason=reason):
                client = _Client()
                status = _Status()
                logger = Mock(spec=ProviderEventLogging)
                self.assertEqual(
                    await _recover(
                        store=store,
                        client=client,
                        status=status,
                        event_logging=logger,
                    ),
                    1,
                )
                fatal = next(
                    call.args[0]
                    for call in logger.emit.call_args_list
                    if type(call.args[0]) is FatalRun
                )
                self.assertEqual(fatal.reason, reason)
                self.assertEqual(client.calls, [])

    async def test_retained_redelivery_cutoff_uses_delay_only_pacing(
        self,
    ) -> None:
        store = _Store(_intent())
        client = _Client()
        status = _Status()
        pace = AsyncMock(return_value=True)

        async def deliver(_intent: TerminalIntent, **arguments: object) -> object:
            await arguments["wait_before_redelivery"]()
            raise AssertionError("cutoff did not cross the retry callback")

        with patch.object(
            recovery._terminal_delivery,
            "deliver_retained_terminal_intent",
            side_effect=deliver,
        ):
            self.assertEqual(
                await _recover(
                    store=store,
                    client=client,
                    status=status,
                    pace=pace,
                ),
                1,
            )
        self.assertIsNone(pace.await_args.args[0])
        self.assertEqual(pace.await_args.args[1], 12.0)
        self.assertEqual(client.calls, [])

    async def test_stop_after_terminal_slots_prevents_inventory_request(self) -> None:
        status = _Status()

        class StopAfterLoad(_Store):
            def load(self) -> None:
                self.calls.append("load")
                status.stop_event.set()

        client = _Client()
        self.assertEqual(
            await _recover(store=StopAfterLoad(), client=client, status=status),
            0,
        )
        self.assertEqual(client.calls, [])

    async def test_inventory_outage_uses_stop_aware_pacing_and_recovers_once(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryUnavailable(),
            ExecutionAttemptInventoryUnavailable(),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        status = _Status()
        pace = AsyncMock(return_value=False)
        logger = Mock(spec=ProviderEventLogging)
        result = await _recover(
            client=client, status=status, pace=pace, event_logging=logger
        )
        self.assertIsNone(result)
        self.assertEqual(
            [type(call.args[0]) for call in logger.emit.call_args_list],
            [StartupAttemptRecoveryUnavailable, StartupAttemptRecoveryRecovered],
        )
        self.assertEqual(logger.emit.call_args_list[0].args[0].operation, "inventory")
        self.assertEqual(pace.await_count, 2)
        for call in pace.await_args_list:
            self.assertIs(call.args[0], status.stop_event)
            self.assertEqual(call.args[1], 12.0)

    async def test_inventory_cutoff_returns_zero(self) -> None:
        client = _Client()
        client.inventory = [ExecutionAttemptInventoryUnavailable()]
        status = _Status()
        self.assertEqual(
            await _recover(
                client=client,
                status=status,
                pace=AsyncMock(return_value=True),
            ),
            0,
        )

    async def test_point_read_binds_one_exact_interrupted_fail_then_relists(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor="YQ"),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        client.reads = [b"snapshot"]
        status = _Status()
        with (
            patch.object(
                recovery,
                "parse_attempt_read_response",
                return_value=AttemptSnapshot(
                    _ATTEMPT_REF, "job:test", "in_progress", "open"
                ),
            ) as parse,
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                new=AsyncMock(return_value=_intent()),
            ) as retain,
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                new=AsyncMock(return_value=_receipt()),
            ),
        ):
            result = await _recover(client=client, status=status)
        self.assertIsNone(result)
        parse.assert_called_once_with(
            b"snapshot",
            expected_execution_attempt_ref=_ATTEMPT_REF,
            expected_job_ref="job:test",
        )
        command = retain.await_args.kwargs["command"]
        self.assertEqual(command.failure_code, "provider_execution_interrupted")
        self.assertEqual(
            command.failure_message,
            "The provider process was interrupted before this execution completed.",
        )
        self.assertEqual(retain.await_args.kwargs["provider_attempt_key"], _ATTEMPT_KEY)
        self.assertEqual(retain.await_args.kwargs["job_ref"], "job:test")
        self.assertEqual(
            [call for call in client.calls if call[0] == "inventory"],
            [("inventory", (1, None)), ("inventory", (1, None))],
        )

    async def test_cleanup_conflict_terminal_observation_retires_and_relists(
        self,
    ) -> None:
        for attempt_state in ("succeeded", "failed"):
            with self.subTest(attempt_state=attempt_state):
                timeline: list[str] = []

                class TrackingStore(_Store):
                    def clear(self, intent: TerminalIntent, /) -> None:
                        timeline.append("retire")
                        super().clear(intent)

                class TrackingStatus(_Status):
                    def set_attempt_recovery_terminal_redelivery(
                        self, active: bool, /
                    ) -> None:
                        super().set_attempt_recovery_terminal_redelivery(active)
                        if not active:
                            timeline.append("ready")

                client = _Client()
                client.inventory = [
                    ExecutionAttemptInventoryPage(
                        attempts=(_ITEM,), next_cursor=None
                    ),
                    ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
                ]
                client.reads = [
                    _attempt_read_response("in_progress"),
                    _attempt_read_response(attempt_state),
                ]
                client.failures = [_provider_protocol.ExecutionAttemptConflict()]
                store = TrackingStore()
                status = TrackingStatus()
                logger = Mock(spec=ProviderEventLogging)

                def emit(event: object) -> None:
                    if type(event) is StartupAttemptRecoveryTerminalObserved:
                        timeline.append("terminal_observed")

                logger.emit.side_effect = emit
                result = await _recover(
                    store=store,
                    client=client,
                    status=status,
                    event_logging=logger,
                )

                self.assertIsNone(result)
                self.assertIsNone(store.intent)
                self.assertEqual(store.calls, ["claim", "load", "retain", "clear"])
                self.assertEqual(
                    timeline[-3:],
                    ["terminal_observed", "retire", "ready"],
                )
                observed = [
                    call.args[0]
                    for call in logger.emit.call_args_list
                    if type(call.args[0])
                    is StartupAttemptRecoveryTerminalObserved
                ]
                self.assertEqual(len(observed), 1)
                self.assertEqual(observed[0].provider_attempt_key, _ATTEMPT_KEY)
                self.assertEqual(observed[0].execution_attempt_ref, _ATTEMPT_REF)
                self.assertEqual(observed[0].attempt_state, attempt_state)
                self.assertFalse(
                    any(
                        type(call.args[0]) is recovery._events.AttemptFailed
                        for call in logger.emit.call_args_list
                    )
                )
                self.assertNotIn(("reconciliation", None), status.calls)

    async def test_cleanup_conflict_in_progress_keeps_intent_and_holds(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None)
        ]
        client.reads = [b"before-cleanup", b"after-conflict"]
        status = _Status()
        retained = _intent()
        conflict = FailReconciliationNeeded(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "3" * 64,
            reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
        )
        with (
            patch.object(
                recovery,
                "parse_attempt_read_response",
                side_effect=(
                    AttemptSnapshot(
                        _ATTEMPT_REF, "job:test", "in_progress", "open"
                    ),
                    AttemptSnapshot(
                        _ATTEMPT_REF, "job:test", "in_progress", "open"
                    ),
                ),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                new=AsyncMock(return_value=retained),
            ),
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                new=AsyncMock(return_value=conflict),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retire_terminal_intent",
                new=AsyncMock(),
            ) as retire,
        ):
            self.assertEqual(await _recover(client=client, status=status), 1)
        retire.assert_not_awaited()
        self.assertIn(("reconciliation", None), status.calls)

    async def test_cleanup_conflict_retries_observation_outage_without_hold(
        self,
    ) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        client.reads = [
            b"before-cleanup",
            _provider_protocol.ExecutionAttemptReadUnavailable(),
            b"after-outage",
        ]
        status = _Status()
        pace = AsyncMock(return_value=False)
        logger = Mock(spec=ProviderEventLogging)
        retained = _intent()
        conflict = FailReconciliationNeeded(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "3" * 64,
            reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
        )
        with (
            patch.object(
                recovery,
                "parse_attempt_read_response",
                side_effect=(
                    AttemptSnapshot(
                        _ATTEMPT_REF, "job:test", "in_progress", "open"
                    ),
                    AttemptSnapshot(
                        _ATTEMPT_REF, "job:test", "succeeded", "open"
                    ),
                ),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                new=AsyncMock(return_value=retained),
            ),
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                new=AsyncMock(return_value=conflict),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retire_terminal_intent",
                new=AsyncMock(),
            ) as retire,
        ):
            self.assertIsNone(
                await _recover(
                    client=client,
                    status=status,
                    pace=pace,
                    event_logging=logger,
                )
            )
        retire.assert_awaited_once()
        pace.assert_awaited_once_with(status.stop_event, 12.0)
        self.assertNotIn(("reconciliation", None), status.calls)
        availability_events = [
            call.args[0]
            for call in logger.emit.call_args_list
            if type(call.args[0])
            in {
                StartupAttemptRecoveryUnavailable,
                StartupAttemptRecoveryRecovered,
            }
        ]
        self.assertEqual(
            [type(event) for event in availability_events],
            [StartupAttemptRecoveryUnavailable, StartupAttemptRecoveryRecovered],
        )
        self.assertEqual(
            [event.operation for event in availability_events],
            ["attempt_read", "attempt_read"],
        )

    async def test_cleanup_conflict_not_found_remains_unresolved(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None)
        ]
        client.reads = [
            b"before-cleanup",
            _provider_protocol.ExecutionAttemptNotFound(),
        ]
        status = _Status()
        retained = _intent()
        conflict = FailReconciliationNeeded(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "3" * 64,
            reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
        )
        with (
            patch.object(
                recovery,
                "parse_attempt_read_response",
                return_value=AttemptSnapshot(
                    _ATTEMPT_REF, "job:test", "in_progress", "open"
                ),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                new=AsyncMock(return_value=retained),
            ),
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                new=AsyncMock(return_value=conflict),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retire_terminal_intent",
                new=AsyncMock(),
            ) as retire,
        ):
            self.assertEqual(await _recover(client=client, status=status), 1)
        retire.assert_not_awaited()
        self.assertIn(("reconciliation", None), status.calls)

    async def test_cleanup_conflict_invalid_observation_never_retires(
        self,
    ) -> None:
        failure = _provider_protocol.ProviderProtocolFailure(
            reason=_provider_protocol.ProviderProtocolFailureReason.BAD_REQUEST,
            commit_certainty=(
                _provider_protocol.ExecutionAttemptCommitCertainty
                .PROVEN_NOT_COMMITTED
            ),
        )
        for second_read, parse_error, expected_reason in (
            (object(), None, "startup_attempt_read_result"),
            (failure, None, "startup_attempt_read:bad_request"),
            (b"invalid", AttemptReadError("response_shape"),
             "startup_attempt_read:response_shape"),
        ):
            with self.subTest(expected_reason=expected_reason):
                client = _Client()
                client.inventory = [
                    ExecutionAttemptInventoryPage(
                        attempts=(_ITEM,), next_cursor=None
                    )
                ]
                client.reads = [b"before-cleanup", second_read]
                logger = Mock(spec=ProviderEventLogging)
                retained = _intent()
                conflict = FailReconciliationNeeded(
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                    terminal_command_sha256="sha256:" + "3" * 64,
                    reason=(
                        TerminalReconciliationReason
                        .EXECUTION_ATTEMPT_CONFLICT
                    ),
                )
                parse_outcomes: list[object] = [
                    AttemptSnapshot(
                        _ATTEMPT_REF, "job:test", "in_progress", "open"
                    )
                ]
                if parse_error is not None:
                    parse_outcomes.append(parse_error)

                def parse(*_args: object, **_kwargs: object) -> AttemptSnapshot:
                    outcome = parse_outcomes.pop(0)
                    if isinstance(outcome, Exception):
                        raise outcome
                    return outcome

                with (
                    patch.object(
                        recovery,
                        "parse_attempt_read_response",
                        side_effect=parse,
                    ),
                    patch.object(
                        recovery._terminal_delivery,
                        "retain_terminal_command",
                        new=AsyncMock(return_value=retained),
                    ),
                    patch.object(
                        recovery._terminal_delivery,
                        "deliver_retained_terminal_intent",
                        new=AsyncMock(return_value=conflict),
                    ),
                    patch.object(
                        recovery._terminal_delivery,
                        "retire_terminal_intent",
                        new=AsyncMock(),
                    ) as retire,
                ):
                    self.assertEqual(
                        await _recover(client=client, event_logging=logger),
                        1,
                    )

                retire.assert_not_awaited()
                fatal = next(
                    call.args[0]
                    for call in logger.emit.call_args_list
                    if type(call.args[0]) is FatalRun
                )
                self.assertEqual(fatal.reason, expected_reason)

    async def test_cleanup_conflict_identity_drift_is_fatal_and_retained(
        self,
    ) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None)
        ]
        client.reads = [
            _attempt_read_response("in_progress"),
            _attempt_read_response("failed", job_ref="job:other"),
        ]
        client.failures = [_provider_protocol.ExecutionAttemptConflict()]
        store = _Store()
        status = _Status()
        logger = Mock(spec=ProviderEventLogging)

        self.assertEqual(
            await _recover(
                store=store,
                client=client,
                status=status,
                event_logging=logger,
            ),
            1,
        )

        self.assertIs(type(store.intent), TerminalIntent)
        self.assertNotIn("clear", store.calls)
        self.assertNotIn(("reconciliation", None), status.calls)
        self.assertFalse(
            any(
                type(call.args[0]) is StartupAttemptRecoveryTerminalObserved
                for call in logger.emit.call_args_list
            )
        )
        fatal = next(
            call.args[0]
            for call in logger.emit.call_args_list
            if type(call.args[0]) is FatalRun
        )
        self.assertEqual(fatal.reason, "startup_attempt_read:job_ref_mismatch")

    async def test_stop_after_point_read_prevents_terminal_retention(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None)
        ]
        client.reads = [b"snapshot"]
        status = _Status()

        def snapshot(*_args: object, **_kwargs: object) -> AttemptSnapshot:
            status.stop_event.set()
            return AttemptSnapshot(_ATTEMPT_REF, "job:test", "in_progress", "open")

        with (
            patch.object(recovery, "parse_attempt_read_response", side_effect=snapshot),
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                new=AsyncMock(),
            ) as retain,
        ):
            result = await _recover(client=client, status=status)
        self.assertEqual(result, 0)
        retain.assert_not_awaited()

    async def test_terminal_retry_callbacks_preserve_interrupt_authority(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        client.reads = [b"snapshot"]
        status = _Status()
        pace = AsyncMock(return_value=False)

        async def retain(**arguments: object) -> TerminalIntent:
            self.assertTrue(
                await arguments["wait_before_retention_retry"](
                    TerminalIntentUnavailable(
                        operation="retain", reason="filesystem_unavailable"
                    )
                )
            )
            return _intent()

        async def deliver(_intent: TerminalIntent, **arguments: object) -> AttemptFailReceipt:
            self.assertTrue(await arguments["wait_before_redelivery"]())
            return _receipt()

        with (
            patch.object(
                recovery,
                "parse_attempt_read_response",
                return_value=AttemptSnapshot(
                    _ATTEMPT_REF, "job:test", "in_progress", "open"
                ),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                side_effect=retain,
            ),
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                side_effect=deliver,
            ),
        ):
            self.assertIsNone(
                await _recover(client=client, status=status, pace=pace)
            )
        self.assertIs(pace.await_args_list[0].args[0], status.stop_event)
        self.assertIsNone(pace.await_args_list[1].args[0])
        self.assertEqual([call.args[1] for call in pace.await_args_list], [12.0, 12.0])

    async def test_reconciliation_is_process_owned_without_lane_identity(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None)
        ]
        client.reads = [b"snapshot"]
        status = _Status()
        logger = Mock(spec=ProviderEventLogging)
        evidence = FailReconciliationNeeded(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "3" * 64,
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        )
        with (
            patch.object(
                recovery,
                "parse_attempt_read_response",
                return_value=AttemptSnapshot(
                    _ATTEMPT_REF, "job:test", "in_progress", "open"
                ),
            ),
            patch.object(
                recovery._terminal_delivery,
                "retain_terminal_command",
                new=AsyncMock(return_value=_intent()),
            ),
            patch.object(
                recovery._terminal_delivery,
                "deliver_retained_terminal_intent",
                new=AsyncMock(return_value=evidence),
            ),
        ):
            result = await _recover(
                client=client, status=status, event_logging=logger
            )
        self.assertEqual(result, 1)
        event = next(
            call.args[0]
            for call in logger.emit.call_args_list
            if type(call.args[0]) is ReconciliationRequired
        )
        self.assertIsNone(event.implementation_ref)
        self.assertIsNone(event.analysis_kind_ref)
        rendered = render_provider_event(event)
        self.assertIn("reconciliation_stage='fail'", rendered)
        self.assertNotIn("implementation_ref", rendered)
        self.assertNotIn("analysis_kind_ref", rendered)
        self.assertIn(("reconciliation", None), status.calls)

    def test_process_reconciliation_projects_complete_and_fail_stages(self) -> None:
        for carrier, stage in (
            (CompleteReconciliationNeeded, "complete"),
            (FailReconciliationNeeded, "fail"),
        ):
            evidence = carrier(
                provider_attempt_key=_ATTEMPT_KEY,
                execution_attempt_ref=_ATTEMPT_REF,
                terminal_command_sha256="sha256:" + "3" * 64,
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            )
            with self.subTest(stage=stage):
                event = recovery._process_reconciliation_event(evidence)
                self.assertEqual(event.reconciliation_stage, stage)
                self.assertIsNone(event.implementation_ref)
                self.assertIsNone(event.analysis_kind_ref)

    async def test_malformed_inventory_and_read_results_fail_bounded(self) -> None:
        for stage in ("inventory", "read"):
            client = _Client()
            if stage == "inventory":
                client.inventory = [object()]
                expected = "startup_attempt_inventory_result"
            else:
                client.inventory = [
                    ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None)
                ]
                client.reads = [object()]
                expected = "startup_attempt_read_result"
            status = _Status()
            logger = Mock(spec=ProviderEventLogging)
            self.assertEqual(
                await _recover(client=client, status=status, event_logging=logger),
                1,
            )
            fatal = next(
                call.args[0]
                for call in logger.emit.call_args_list
                if type(call.args[0]) is FatalRun
            )
            self.assertEqual(fatal.reason, expected)
            self.assertEqual(status.calls[-1], ("fatal", None))


if __name__ == "__main__":
    unittest.main()
