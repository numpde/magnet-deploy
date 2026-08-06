from __future__ import annotations

import asyncio
from dataclasses import fields
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch
import unittest

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
import magnet_provider.analysis_lane_hold as lane_hold
from magnet_provider.attempt_start import AttemptStartReceipt, StartDisposition
from magnet_provider.job_feed import JobFeedPageBudgetReached
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_protocol import ProviderProtocolFailureReason
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import (
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    ExistingInProgress,
    FailReconciliationNeeded,
    FatalRunError,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InvalidStartResponseEvidence,
    ReconciliationEvidence,
    StartConflict,
    StartReconciliationNeeded,
    TerminalReconciliationReason,
    is_reconciliation_evidence,
)


_IDENTITY = AnalysisImplementationIdentity("fixture", "fixture_analysis")
_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
_COMMAND_SHA = "sha256:" + "3" * 64
_STARTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


class _Status:
    def __init__(self, *, stopped: bool = False) -> None:
        self.stop_event = asyncio.Event()
        if stopped:
            self.stop_event.set()
        self.calls: list[tuple[str, object]] = []

    def set_hold(self, *, implementation_ref: str, status: ProviderHoldStatus) -> None:
        self.calls.append(("status", (implementation_ref, status)))
        self.stop_event.set()


class AnalysisLaneHoldTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.event_logging = ProviderEventLogging.load()

    def test_non_reconciliation_hold_mapping_is_exact(self) -> None:
        cases = (
            (
                JobFeedPageBudgetReached(has_provider_execution_attempt=True),
                _events.FeedCapacityReached,
                ProviderHoldStatus.FEED_CAPACITY,
                {"has_provider_execution_attempt": True},
            ),
            (
                JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                _events.FeedCapacityReached,
                ProviderHoldStatus.FEED_CAPACITY,
                {"has_provider_execution_attempt": False},
            ),
            (
                ExistingInProgress(self._receipt()),
                _events.AttemptInProgress,
                ProviderHoldStatus.ATTEMPT_IN_PROGRESS,
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "execution_attempt_ref": _ATTEMPT_REF,
                    "started_at": _STARTED_AT,
                },
            ),
            (
                StartConflict(_ATTEMPT_KEY),
                _events.AttemptConflict,
                ProviderHoldStatus.ATTEMPT_CONFLICT,
                {"provider_attempt_key": _ATTEMPT_KEY},
            ),
        )
        for outcome, event_type, status, expected in cases:
            with self.subTest(event_type=event_type):
                with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
                    self.assertIs(
                        lane_hold.report_analysis_lane_hold(
                            outcome,
                            identity=_IDENTITY,
                            event_logging=self.event_logging,
                        ),
                        status,
                    )
                event = emit.call_args.args[1]
                self.assertIs(type(event), event_type)
                self.assertEqual(_fields(event), expected)

    def test_every_reconciliation_carrier_projects_exactly(self) -> None:
        cases = self._reconciliation_cases()
        for outcome, expected in cases:
            with self.subTest(carrier=type(outcome).__name__):
                self.assertTrue(is_reconciliation_evidence(outcome))
                with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
                    status = lane_hold.report_analysis_lane_hold(
                        outcome,
                        identity=_IDENTITY,
                        event_logging=self.event_logging,
                    )
                self.assertIs(status, ProviderHoldStatus.RECONCILIATION)
                event = emit.call_args.args[1]
                self.assertIs(type(event), _events.ReconciliationRequired)
                self.assertEqual(_fields(event), expected)

    def test_membership_is_closed_and_fatal_uses_the_same_authority(self) -> None:
        for outcome, _expected in self._reconciliation_cases():
            self.assertTrue(is_reconciliation_evidence(outcome))
            self.assertIs(
                FatalRunError("test", reconciliation=outcome).reconciliation,
                outcome,
            )

        class Lookalike:
            pass

        class Derived(AnalysisReconciliationNeeded):
            pass

        valid = self._reconciliation_cases()[1][0]
        self.assertFalse(is_reconciliation_evidence(Lookalike()))
        self.assertFalse(
            is_reconciliation_evidence(
                Derived(
                    reason=valid.reason,
                    provider_attempt_key=valid.provider_attempt_key,
                    execution_attempt_ref=valid.execution_attempt_ref,
                )
            )
        )
        with self.assertRaisesRegex(TypeError, "hold outcome is invalid"):
            lane_hold.report_analysis_lane_hold(
                Lookalike(),
                identity=_IDENTITY,
                event_logging=self.event_logging,
            )

    async def test_blocking_hold_orders_event_status_and_wait(self) -> None:
        status = _Status()
        order: list[str] = []
        with patch.object(
            ProviderEventLogging,
            "emit",
            autospec=True,
            side_effect=lambda *_args: order.append("event"),
        ):
            original_set_hold = status.set_hold

            def set_hold(*, implementation_ref: str, status: ProviderHoldStatus) -> None:
                order.append("status")
                original_set_hold(implementation_ref=implementation_ref, status=status)

            status.set_hold = set_hold  # type: ignore[method-assign]
            self.assertEqual(
                await lane_hold.hold_analysis_lane(
                    status,
                    StartConflict(_ATTEMPT_KEY),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                ),
                1,
            )
        self.assertEqual(order, ["event", "status"])
        self.assertEqual(status.calls[0][1][1], ProviderHoldStatus.ATTEMPT_CONFLICT)

    async def test_blocking_hold_validates_before_effects_and_preserves_failures(self) -> None:
        malformed_status = object()
        with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
            with self.assertRaises(TypeError):
                await lane_hold.hold_analysis_lane(
                    malformed_status,
                    StartConflict(_ATTEMPT_KEY),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        emit.assert_not_called()

        status = _Status()
        with patch.object(
            ProviderEventLogging, "emit", side_effect=RuntimeError("event")
        ) as emit:
            with self.assertRaises(RuntimeError):
                await lane_hold.hold_analysis_lane(
                    status,
                    StartConflict(_ATTEMPT_KEY),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        emit.assert_called_once()
        self.assertEqual(status.calls, [])

        status = _Status()
        status.set_hold = Mock(side_effect=RuntimeError("status"))  # type: ignore[method-assign]
        with patch.object(ProviderEventLogging, "emit", autospec=True), patch.object(
            status.stop_event, "wait", new_callable=AsyncMock
        ) as wait:
            with self.assertRaises(RuntimeError):
                await lane_hold.hold_analysis_lane(
                    status,
                    StartConflict(_ATTEMPT_KEY),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        wait.assert_not_awaited()

    async def test_blocking_hold_accepts_set_stop_and_cancellation_propagates(self) -> None:
        stopped = _Status(stopped=True)
        with patch.object(ProviderEventLogging, "emit", autospec=True):
            self.assertEqual(
                await lane_hold.hold_analysis_lane(
                    stopped,
                    StartConflict(_ATTEMPT_KEY),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                ),
                1,
            )

        status = _Status()
        board = status

        def hold(*, implementation_ref: str, status: ProviderHoldStatus) -> None:
            board.calls.append(("status", (implementation_ref, status)))

        status.set_hold = hold  # type: ignore[method-assign]
        task = asyncio.create_task(
            lane_hold.hold_analysis_lane(
                status,
                StartConflict(_ATTEMPT_KEY),
                identity=_IDENTITY,
                event_logging=self.event_logging,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    @staticmethod
    def _receipt() -> AttemptStartReceipt:
        return AttemptStartReceipt(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            started_at=_STARTED_AT,
            disposition=StartDisposition.REPLAYED_IN_PROGRESS,
        )

    @staticmethod
    def _reconciliation_cases() -> tuple[tuple[ReconciliationEvidence, dict[str, object]], ...]:
        return (
            (
                StartReconciliationNeeded(
                    _ATTEMPT_KEY,
                    protocol_failure_reason=ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ),
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "reconciliation_stage": "start",
                    "reconciliation_evidence": "required",
                    "execution_attempt_ref": None,
                    "terminal_command_sha256": None,
                    "reconciliation_reason": None,
                    "protocol_failure_reason": ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    "implementation_ref": _IDENTITY.implementation_ref,
                    "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
                },
            ),
            (
                AnalysisReconciliationNeeded(
                    reason=AnalysisReconciliationReason.INDETERMINATE,
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                ),
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "reconciliation_stage": "analysis",
                    "reconciliation_evidence": "required",
                    "execution_attempt_ref": _ATTEMPT_REF,
                    "terminal_command_sha256": None,
                    "reconciliation_reason": "analysis_indeterminate",
                    "protocol_failure_reason": None,
                    "implementation_ref": _IDENTITY.implementation_ref,
                    "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
                },
            ),
            *AnalysisLaneHoldTests._terminal_reconciliation_cases("complete"),
            *AnalysisLaneHoldTests._terminal_reconciliation_cases("fail"),
            (
                InvalidStartResponseEvidence(
                    reason="invalid_response_json",
                    provider_attempt_key=_ATTEMPT_KEY,
                ),
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "reconciliation_stage": "start",
                    "reconciliation_evidence": "invalid_response",
                    "execution_attempt_ref": None,
                    "terminal_command_sha256": None,
                    "reconciliation_reason": "invalid_response_json",
                    "protocol_failure_reason": None,
                    "implementation_ref": _IDENTITY.implementation_ref,
                    "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
                },
            ),
            (
                DriftingStartResponseEvidence(
                    reason="job_ref_mismatch",
                    provider_attempt_key=_ATTEMPT_KEY,
                ),
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "reconciliation_stage": "start",
                    "reconciliation_evidence": "drifting_response",
                    "execution_attempt_ref": None,
                    "terminal_command_sha256": None,
                    "reconciliation_reason": "job_ref_mismatch",
                    "protocol_failure_reason": None,
                    "implementation_ref": _IDENTITY.implementation_ref,
                    "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
                },
            ),
        )

    @staticmethod
    def _terminal_reconciliation_cases(stage: str) -> tuple[tuple[ReconciliationEvidence, dict[str, object]], ...]:
        reason = (
            TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
            if stage == "complete"
            else TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
        )
        carrier = (
            CompleteReconciliationNeeded
            if stage == "complete"
            else FailReconciliationNeeded
        )
        invalid = (
            InvalidCompleteResponseEvidence
            if stage == "complete"
            else InvalidFailResponseEvidence
        )
        drifting = (
            DriftingCompleteResponseEvidence
            if stage == "complete"
            else DriftingFailResponseEvidence
        )
        base = {
            "provider_attempt_key": _ATTEMPT_KEY,
            "reconciliation_stage": stage,
            "reconciliation_evidence": "required",
            "execution_attempt_ref": _ATTEMPT_REF,
            "terminal_command_sha256": _COMMAND_SHA,
            "reconciliation_reason": reason.value,
            "protocol_failure_reason": None,
            "implementation_ref": _IDENTITY.implementation_ref,
            "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
        }
        return (
            (carrier(reason=reason, provider_attempt_key=_ATTEMPT_KEY, execution_attempt_ref=_ATTEMPT_REF, terminal_command_sha256=_COMMAND_SHA), base),
            (invalid(reason="invalid_response_json", provider_attempt_key=_ATTEMPT_KEY, execution_attempt_ref=_ATTEMPT_REF, terminal_command_sha256=_COMMAND_SHA), {**base, "reconciliation_evidence": "invalid_response", "reconciliation_reason": "invalid_response_json"}),
            (drifting(reason="result_fingerprint_mismatch", provider_attempt_key=_ATTEMPT_KEY, execution_attempt_ref=_ATTEMPT_REF, terminal_command_sha256=_COMMAND_SHA), {**base, "reconciliation_evidence": "drifting_response", "reconciliation_reason": "result_fingerprint_mismatch"}),
            (
                carrier(
                    reason=(
                        TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                        if stage == "complete"
                        else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                    ),
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                    terminal_command_sha256=_COMMAND_SHA,
                    protocol_failure_reason=ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ),
                {
                    **base,
                    "reconciliation_reason": (
                        TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE.value
                        if stage == "complete"
                        else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED.value
                    ),
                    "protocol_failure_reason": ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                },
            ),
        )


def _fields(event: object) -> dict[str, object]:
    return {field.name: getattr(event, field.name) for field in fields(event)}
