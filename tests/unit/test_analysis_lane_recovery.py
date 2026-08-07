"""Prove retained-terminal startup recovery as one process campaign."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch
import unittest

import magnet_provider.analysis_lane_recovery as recovery
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.attempt_outcome import (
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    prepare_attempt_fail,
)
from magnet_provider.attempt_start import AttemptStartReceipt, StartDisposition
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_pacing import ProviderPacingError
from magnet_provider.provider_events import (
    FatalRun,
    StatusPublishFailed,
    TerminalIntentRecovered,
    TerminalIntentRetired,
    TerminalIntentStoreRecovered,
    TerminalIntentStoreUnavailable,
)
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptUnavailable,
)
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.provider_status import StatusPublishError
from magnet_provider.run_generation import CreatedAtWindow
from magnet_provider.run_outcome import (
    CompleteReconciliationNeeded,
    FatalRunError,
    FailReconciliationNeeded,
    JobCancelled,
    TerminalReconciliationReason,
)
from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentUnavailable,
)


_IDENTITY = AnalysisImplementationIdentity("fixture", "fixture_analysis")
_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64


def _policy() -> AnalysisLanePolicy:
    return AnalysisLanePolicy(
        generation_id="test-generation",
        generation_scope=CreatedAtWindow(datetime(2026, 1, 1, tzinfo=UTC)),
        feed_page_size=50,
        feed_maximum_pages=2,
        operational_poll_interval_seconds=5,
        maximum_cancellation_observation_gap_seconds=45,
        analysis_unavailable_initial_retry_interval_seconds=5,
        analysis_unavailable_maximum_retry_interval_seconds=12,
    )


def _intent() -> TerminalIntent:
    return TerminalIntent(
        server_a_origin="https://server-a.test",
        provider_http_contract_id="nmr.provider.http.v1",
        provider_ref="provider:test",
        provider_attempt_key=_ATTEMPT_KEY,
        job_ref="job:test",
        command=prepare_attempt_fail(
            execution_attempt_ref=_ATTEMPT_REF,
            failure_code="model_output_invalid",
            failure_message="retained terminal command",
        ),
    )


class _Status:
    def __init__(self, *, stopped: bool = False) -> None:
        self.stop_event = asyncio.Event()
        if stopped:
            self.stop_event.set()
        self.calls: list[tuple[str, object]] = []
        self.publish_fatal_error: Exception | None = None

    def set_terminal_redelivery(self, implementation_ref: str, active: bool, /) -> None:
        self.calls.append(("terminal", (implementation_ref, active)))

    def set_hold(self, *, implementation_ref: str, status: ProviderHoldStatus) -> None:
        self.calls.append(("hold", (implementation_ref, status)))
        self.stop_event.set()

    def publish_fatal(self) -> None:
        self.calls.append(("fatal", None))
        if self.publish_fatal_error is not None:
            raise self.publish_fatal_error


class _Store:
    def __init__(self, intent: TerminalIntent | None = None) -> None:
        self.intent = intent
        self.claim_outcomes: list[Exception] = []
        self.load_outcomes: list[Exception] = []
        self.calls: list[str] = []
        self.claim_result: object = None
        self.load_result: object = intent

    def clear(self, _intent: TerminalIntent) -> None:
        raise AssertionError("clear was not expected")

    def acquire_runtime_ownership(self) -> object:
        self.calls.append("claim")
        if self.claim_outcomes:
            raise self.claim_outcomes.pop(0)
        return self.claim_result

    def load(self) -> object:
        self.calls.append("load")
        if self.load_outcomes:
            raise self.load_outcomes.pop(0)
        return self.load_result


class _Provider:
    async def complete_attempt(self, _command: object) -> object:
        raise AssertionError("complete was not expected")

    async def fail_attempt(self, _command: object) -> object:
        raise AssertionError("fail was not expected")

    async def read_execution_attempt(self, _execution_attempt_ref: str) -> object:
        raise AssertionError("read was not expected")


async def _recover(
    *,
    store: _Store | object | None = None,
    status: _Status | object | None = None,
    provider: object | None = None,
    forced: asyncio.Event | object | None = None,
    pace: object | None = None,
    identity: object = _IDENTITY,
    policy: object | None = None,
    event_logging: Mock | None = None,
) -> int | None:
    event_logging = (
        Mock(spec=ProviderEventLogging)
        if event_logging is None
        else event_logging
    )
    with patch.object(ProviderEventLogging, "load", return_value=event_logging):
        return await recovery.recover_retained_terminal_intent(
            identity=identity,
            policy=_policy() if policy is None else policy,
            terminal_intents=_Store() if store is None else store,
            provider_client=_Provider() if provider is None else provider,
            status_board=_Status() if status is None else status,
            forced_shutdown=asyncio.Event() if forced is None else forced,
            pace=AsyncMock(return_value=False) if pace is None else pace,
        )


class AnalysisLaneRecoveryBoundaryTests(unittest.IsolatedAsyncioTestCase):

    async def test_validation_and_preexisting_stop_have_no_effects(self) -> None:
        store = _Store()
        status = _Status(stopped=True)
        event_load = Mock()
        with patch.object(ProviderEventLogging, "load", event_load):
            result = await recovery.recover_retained_terminal_intent(
                identity=_IDENTITY,
                policy=_policy(),
                terminal_intents=store,
                provider_client=_Provider(),
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
            )
        self.assertEqual(result, 0)
        self.assertEqual(store.calls, [])
        event_load.assert_not_called()

        for name, value in (
            ("identity", object()),
            ("policy", object()),
            ("terminal_intents", object()),
            ("provider_client", object()),
            ("status_board", object()),
            ("forced_shutdown", object()),
            ("pace", object()),
        ):
            arguments: dict[str, object] = {
                "identity": _IDENTITY,
                "policy": _policy(),
                "terminal_intents": _Store(),
                "provider_client": _Provider(),
                "status_board": _Status(),
                "forced_shutdown": asyncio.Event(),
                "pace": AsyncMock(return_value=False),
            }
            arguments[name] = value
            with self.subTest(name=name), self.assertRaises(
                (TypeError, ValueError, ProviderPacingError)
            ):
                await recovery.recover_retained_terminal_intent(**arguments)  # type: ignore[arg-type]

    async def test_empty_slot_retries_store_phases_and_restores_ready(self) -> None:
        store = _Store()
        store.claim_outcomes = [
            TerminalIntentUnavailable(operation="claim", reason="filesystem_unavailable"),
            TerminalIntentUnavailable(operation="claim", reason="filesystem_unavailable"),
        ]
        store.load_outcomes = [
            TerminalIntentUnavailable(operation="load", reason="record_unreadable"),
        ]
        status = _Status()
        pace = AsyncMock(return_value=False)
        event_logging = Mock(spec=ProviderEventLogging)
        with patch.object(ProviderEventLogging, "load", return_value=event_logging):
            result = await recovery.recover_retained_terminal_intent(
                identity=_IDENTITY,
                policy=_policy(),
                terminal_intents=store,
                provider_client=_Provider(),
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )
        self.assertIsNone(result)
        self.assertEqual(store.calls, ["claim", "claim", "claim", "load", "load"])
        self.assertEqual(pace.await_count, 3)
        self.assertEqual(
            status.calls,
            [
                ("terminal", (_IDENTITY.implementation_ref, True)),
                ("terminal", (_IDENTITY.implementation_ref, False)),
            ],
        )
        event_types = [call.args[0].__class__ for call in event_logging.emit.call_args_list]
        self.assertEqual(event_types.count(TerminalIntentStoreUnavailable), 2)
        self.assertEqual(event_types.count(TerminalIntentStoreRecovered), 1)

    async def test_loaded_intent_is_recovered_delivered_retired_and_ready(self) -> None:
        intent = _intent()
        store = _Store(intent)
        status = _Status()
        pace = AsyncMock(return_value=False)
        receipt = AttemptFailReceipt(
            execution_attempt_ref=_ATTEMPT_REF,
            committed_at=datetime(2026, 1, 1, tzinfo=UTC),
            replayed=True,
        )
        event_logging = Mock(spec=ProviderEventLogging)
        with (
            patch.object(ProviderEventLogging, "load", return_value=event_logging),
            patch(
                "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
                new=AsyncMock(return_value=receipt),
            ) as deliver,
        ):
            result = await recovery.recover_retained_terminal_intent(
                identity=_IDENTITY,
                policy=_policy(),
                terminal_intents=store,
                provider_client=_Provider(),
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )
        self.assertIsNone(result)
        deliver.assert_awaited_once()
        self.assertIs(deliver.call_args.args[0], intent)
        self.assertIs(deliver.call_args.kwargs["terminal_intents"], store)
        self.assertTrue(deliver.call_args.kwargs["prior_delivery_commit_possible"])
        event_types = [call.args[0].__class__ for call in event_logging.emit.call_args_list]
        self.assertEqual(event_types, [TerminalIntentRecovered, TerminalIntentRetired])
        self.assertEqual(
            status.calls,
            [
                ("terminal", (_IDENTITY.implementation_ref, True)),
                ("terminal", (_IDENTITY.implementation_ref, False)),
            ],
        )

    async def test_post_load_stop_prevents_observation_and_delivery(self) -> None:
        store = _Store(_intent())
        status = _Status()
        original_load = store.load

        def load_and_stop() -> TerminalIntent | None:
            intent = original_load()
            status.stop_event.set()
            return intent  # type: ignore[return-value]

        store.load = load_and_stop  # type: ignore[method-assign]
        event_logging = Mock(spec=ProviderEventLogging)
        with (
            patch.object(ProviderEventLogging, "load", return_value=event_logging),
            patch(
                "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent"
            ) as deliver,
        ):
            result = await recovery.recover_retained_terminal_intent(
                identity=_IDENTITY,
                policy=_policy(),
                terminal_intents=store,
                provider_client=_Provider(),
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
            )
        self.assertEqual(result, 0)
        deliver.assert_not_called()
        event_logging.emit.assert_not_called()

    async def test_cutoff_uses_delay_only_pacing_and_returns_one(self) -> None:
        intent = _intent()
        status = _Status()
        forced = asyncio.Event()
        pace = AsyncMock(return_value=True)

        async def deliver(_intent: TerminalIntent, **kwargs: object) -> object:
            wait = kwargs["wait_before_redelivery"]
            await wait()  # type: ignore[operator]
            raise AssertionError("cutoff did not cross recovery boundary")

        with patch(
            "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
            new=deliver,
        ):
            result = await _recover(
                store=_Store(intent), status=status, forced=forced, pace=pace
            )
        self.assertEqual(result, 1)
        pace.assert_awaited_once_with(None, 5)

    async def test_reconciliation_hold_and_fatal_publication(self) -> None:
        intent = _intent()
        reconciliation = FailReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256="sha256:" + "3" * 64,
        )
        status = _Status()
        with patch(
            "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
            new=AsyncMock(return_value=reconciliation),
        ), patch(
            "magnet_provider.analysis_lane_recovery._lane_hold.hold_analysis_lane",
            new=AsyncMock(return_value=1),
        ) as hold:
            result = await _recover(store=_Store(intent), status=status)
        self.assertEqual(result, 1)
        hold.assert_awaited_once()

        status = _Status()
        with patch(
            "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
            new=AsyncMock(side_effect=FatalRunError("recovery_failed")),
        ):
            result = await _recover(store=_Store(intent), status=status)
        self.assertEqual(result, 1)
        self.assertEqual(
            status.calls,
            [("terminal", (_IDENTITY.implementation_ref, True)), ("fatal", None)],
        )

        status = _Status()
        status.publish_fatal_error = StatusPublishError()
        event_logging = Mock(spec=ProviderEventLogging)
        with (
            patch.object(ProviderEventLogging, "load", return_value=event_logging),
            patch(
                "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
                new=AsyncMock(side_effect=FatalRunError("recovery_failed")),
            ),
        ):
            result = await recovery.recover_retained_terminal_intent(
                identity=_IDENTITY,
                policy=_policy(),
                terminal_intents=_Store(intent),
                provider_client=_Provider(),
                status_board=status,
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
            )
        self.assertEqual(result, 1)

    async def test_cancellation_from_recovery_pacing_propagates(self) -> None:
        store = _Store()
        store.claim_outcomes = [
            TerminalIntentUnavailable(operation="claim", reason="filesystem_unavailable")
        ]
        pace = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await _recover(store=store, pace=pace)


class AnalysisLaneRecoveryStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_none_claim_result_fails_before_load(self) -> None:
        store = _Store()
        store.claim_result = object()
        status = _Status()
        result = await _recover(store=store, status=status)
        self.assertEqual(result, 1)
        self.assertEqual(store.calls, ["claim"])
        self.assertEqual(status.calls, [("fatal", None)])

    async def test_malformed_load_results_fail_closed_without_recovery_effects(self) -> None:
        class IntentSubclass(TerminalIntent):
            pass

        class Lookalike:
            pass

        intent = _intent()
        subclass = IntentSubclass(
            intent.server_a_origin,
            intent.provider_http_contract_id,
            intent.provider_ref,
            intent.provider_attempt_key,
            intent.job_ref,
            intent.command,
        )
        for loaded in (object(), subclass, Lookalike()):
            with self.subTest(loaded=type(loaded).__name__):
                store = _Store()
                store.load_result = loaded
                status = _Status()
                event_logging = Mock(spec=ProviderEventLogging)
                with patch.object(ProviderEventLogging, "load", return_value=event_logging):
                    result = await _recover(
                        store=store,
                        status=status,
                        event_logging=event_logging,
                    )
                self.assertEqual(result, 1)
                self.assertEqual(store.calls, ["claim", "load"])
                self.assertEqual(status.calls, [("fatal", None)])
                event_logging.emit.assert_called_once()
                self.assertIsInstance(event_logging.emit.call_args.args[0], FatalRun)
                self.assertEqual(event_logging.emit.call_args.args[0].reason, "terminal_intent_load_result")

    async def test_load_cutoff_returns_zero(self) -> None:
        store = _Store()
        store.load_outcomes = [
            TerminalIntentUnavailable(operation="load", reason="record_unreadable")
        ]
        result = await _recover(store=store, pace=AsyncMock(return_value=True))
        self.assertEqual(result, 0)
        self.assertEqual(store.calls, ["claim", "load"])


class AnalysisLaneRecoveryDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_authoritative_outcomes_all_retire_identically(self) -> None:
        outcomes = (
            AttemptCompleteReceipt(
                execution_attempt_ref=_ATTEMPT_REF,
                analysis_result_ref="analysis_result:sha256:" + "4" * 64,
                committed_at=datetime(2026, 1, 1, tzinfo=UTC),
                replayed=True,
            ),
            AttemptFailReceipt(
                execution_attempt_ref=_ATTEMPT_REF,
                committed_at=datetime(2026, 1, 1, tzinfo=UTC),
                replayed=True,
            ),
            JobCancelled(_ATTEMPT_KEY, _ATTEMPT_REF),
        )
        for outcome in outcomes:
            with self.subTest(outcome=type(outcome).__name__):
                status = _Status()
                logging = Mock(spec=ProviderEventLogging)
                with (
                    patch.object(ProviderEventLogging, "load", return_value=logging),
                    patch(
                        "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
                        new=AsyncMock(return_value=outcome),
                    ),
                ):
                    result = await _recover(
                        store=_Store(_intent()),
                        status=status,
                        event_logging=logging,
                    )
                self.assertIsNone(result)
                self.assertEqual(
                    [type(call.args[0]) for call in logging.emit.call_args_list],
                    [TerminalIntentRecovered, TerminalIntentRetired],
                )
                self.assertEqual(status.calls[-1], ("terminal", (_IDENTITY.implementation_ref, False)))


class AnalysisLaneRecoveryFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_retryable_claim_and_load_fail_fatally(self) -> None:
        for phase in ("claim", "load"):
            with self.subTest(phase=phase):
                store = _Store()
                error = TerminalIntentError(operation=phase, reason="corrupt")
                if phase == "claim":
                    store.claim_outcomes = [error]
                else:
                    store.load_outcomes = [error]
                status = _Status()
                result = await _recover(store=store, status=status)
                self.assertEqual(result, 1)
                self.assertIn(("fatal", None), status.calls)

    async def test_fatal_publication_failure_emits_status_publish_failed(self) -> None:
        status = _Status()
        status.publish_fatal_error = StatusPublishError()
        logging = Mock(spec=ProviderEventLogging)
        with (
            patch.object(ProviderEventLogging, "load", return_value=logging),
            patch(
                "magnet_provider.analysis_lane_recovery._terminal_delivery.deliver_retained_terminal_intent",
                new=AsyncMock(side_effect=FatalRunError("recovery_failed")),
            ),
        ):
            result = await _recover(
                store=_Store(_intent()),
                status=status,
                event_logging=logging,
            )
        self.assertEqual(result, 1)
        self.assertEqual(
            [type(call.args[0]) for call in logging.emit.call_args_list],
            [TerminalIntentRecovered, FatalRun, StatusPublishFailed],
        )
