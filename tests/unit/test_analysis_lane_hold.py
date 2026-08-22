from __future__ import annotations

import asyncio
from dataclasses import fields
from unittest.mock import AsyncMock, Mock, patch
import unittest

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
import magnet_provider.analysis_lane_hold as lane_hold
from magnet_provider.job_feed import JobFeedPageBudgetReached
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_protocol import ProviderProtocolFailureReason
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import (
    AttemptStateContradiction,
    CompleteDeliveryUncertainty,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    FailReconciliationNeeded,
    FatalRunError,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    ReconciliationEvidence,
    StartConflict,
    TerminalDeliveryEvidenceReason,
    is_reconciliation_evidence,
)


_IDENTITY = AnalysisImplementationIdentity("fixture", "fixture_analysis")
_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
_COMMAND_SHA = "sha256:" + "3" * 64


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
                FatalRunError("test", evidence=outcome).evidence,
                outcome,
            )

        class Lookalike:
            pass

        class Derived(AttemptStateContradiction):
            pass

        valid = AttemptStateContradiction(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
        )
        self.assertFalse(is_reconciliation_evidence(Lookalike()))
        self.assertFalse(
            is_reconciliation_evidence(
                Derived(
                    provider_attempt_key=valid.provider_attempt_key,
                    execution_attempt_ref=valid.execution_attempt_ref,
                )
            )
        )

        uncertainty = CompleteDeliveryUncertainty(
            reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256=_COMMAND_SHA,
        )
        with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
            with self.assertRaises(TypeError):
                lane_hold.report_analysis_lane_hold(
                    uncertainty,  # type: ignore[arg-type]
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        emit.assert_not_called()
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
    def _reconciliation_cases() -> tuple[tuple[ReconciliationEvidence, dict[str, object]], ...]:
        return (
            (
                AttemptStateContradiction(
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                ),
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "reconciliation_stage": "attempt_observation",
                    "reconciliation_evidence": "required",
                    "execution_attempt_ref": _ATTEMPT_REF,
                    "terminal_command_sha256": None,
                    "reconciliation_reason": "attempt_not_found",
                    "protocol_failure_reason": None,
                    "implementation_ref": _IDENTITY.implementation_ref,
                    "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
                },
            ),
            (
                AttemptStateContradiction(
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                    attempt_state="succeeded",
                    job_state="open",
                ),
                {
                    "provider_attempt_key": _ATTEMPT_KEY,
                    "reconciliation_stage": "attempt_observation",
                    "reconciliation_evidence": "required",
                    "execution_attempt_ref": _ATTEMPT_REF,
                    "terminal_command_sha256": None,
                    "reconciliation_reason": "attempt_succeeded_job_open",
                    "protocol_failure_reason": None,
                    "implementation_ref": _IDENTITY.implementation_ref,
                    "analysis_kind_ref": _IDENTITY.analysis_kind_ref,
                },
            ),
            *AnalysisLaneHoldTests._terminal_reconciliation_cases("complete"),
            *AnalysisLaneHoldTests._terminal_reconciliation_cases("fail"),
        )

    @staticmethod
    def _terminal_reconciliation_cases(stage: str) -> tuple[tuple[ReconciliationEvidence, dict[str, object]], ...]:
        reason = (
            TerminalDeliveryEvidenceReason.EXECUTION_ATTEMPT_NOT_FOUND
            if stage == "complete"
            else TerminalDeliveryEvidenceReason.EXECUTION_ATTEMPT_CONFLICT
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
                        TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE
                        if stage == "complete"
                        else TerminalDeliveryEvidenceReason.DELIVERY_PROVEN_NOT_COMMITTED
                    ),
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                    terminal_command_sha256=_COMMAND_SHA,
                    protocol_failure_reason=ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ),
                {
                    **base,
                    "reconciliation_reason": (
                        TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE.value
                        if stage == "complete"
                        else TerminalDeliveryEvidenceReason.DELIVERY_PROVEN_NOT_COMMITTED.value
                    ),
                    "protocol_failure_reason": ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                },
            ),
        )


def _fields(event: object) -> dict[str, object]:
    return {field.name: getattr(event, field.name) for field in fields(event)}
