"""Prove process startup recovery of API-owned interrupted Attempts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch
import unittest

import magnet_provider.provider_attempt_recovery as recovery
from magnet_provider.attempt_outcome import AttemptFailReceipt, prepare_attempt_fail
from magnet_provider.attempt_read import AttemptSnapshot
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    InProgressExecutionAttempt,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import (
    FatalRun,
    ReconciliationRequired,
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
        raise AssertionError("real retention was not expected")

    def clear(self, _intent: TerminalIntent, /) -> None:
        raise AssertionError("real retirement was not expected")

    def close(self) -> None:
        self.calls.append("close")


class _Client:
    def __init__(self) -> None:
        self.inventory: list[object] = [
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None)
        ]
        self.reads: list[object] = []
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

    async def fail_attempt(self, _command: object, /) -> object:
        raise AssertionError("direct fail was not expected")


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
            retained_terminal_intents=(
                _Store() if store is None else store,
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
        arguments: dict[str, object] = {
            "policy": _policy(),
            "retained_terminal_intents": (store,),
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
                retained_terminal_intents=(store,),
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
                retained_terminal_intents=(orphan, dedicated),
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
                "retain_and_deliver_terminal_command",
                new=AsyncMock(return_value=_receipt()),
            ) as deliver,
        ):
            result = await _recover(client=client, status=status)
        self.assertIsNone(result)
        parse.assert_called_once_with(
            b"snapshot",
            expected_execution_attempt_ref=_ATTEMPT_REF,
            expected_job_ref="job:test",
        )
        command = deliver.await_args.kwargs["command"]
        self.assertEqual(command.failure_code, "provider_execution_interrupted")
        self.assertEqual(
            command.failure_message,
            "The provider process was interrupted before this execution completed.",
        )
        self.assertEqual(deliver.await_args.kwargs["provider_attempt_key"], _ATTEMPT_KEY)
        self.assertEqual(deliver.await_args.kwargs["job_ref"], "job:test")
        self.assertEqual(
            [call for call in client.calls if call[0] == "inventory"],
            [("inventory", (1, None)), ("inventory", (1, None))],
        )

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
                "retain_and_deliver_terminal_command",
                new=AsyncMock(),
            ) as deliver,
        ):
            result = await _recover(client=client, status=status)
        self.assertEqual(result, 0)
        deliver.assert_not_awaited()

    async def test_terminal_retry_callbacks_preserve_interrupt_authority(self) -> None:
        client = _Client()
        client.inventory = [
            ExecutionAttemptInventoryPage(attempts=(_ITEM,), next_cursor=None),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        client.reads = [b"snapshot"]
        status = _Status()
        pace = AsyncMock(return_value=False)

        async def deliver(**arguments: object) -> AttemptFailReceipt:
            self.assertTrue(
                await arguments["wait_before_retention_retry"](
                    TerminalIntentUnavailable(
                        operation="retain", reason="filesystem_unavailable"
                    )
                )
            )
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
                "retain_and_deliver_terminal_command",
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
                "retain_and_deliver_terminal_command",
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
