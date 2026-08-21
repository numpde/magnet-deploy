"""Prove whether established start outcomes hold the lane or resume traversal."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import unittest

from magnet_provider.attempt_start import AttemptStartReceipt, StartDisposition
from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import (
    FatalRunError,
    InvalidStartResponseEvidence,
    ExistingInProgress,
    StaleSelection,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
)

from reconciliation.selected_job_fixtures import (
    PROVIDER_ATTEMPT_KEY,
    ObservedLaneStatus,
    event_logging_that_records_reconciliation,
    run_selected_job_with_lifecycle_error,
    run_selected_job_with_lifecycle_outcome,
)


class StartDecisionTests(unittest.IsolatedAsyncioTestCase):
    """Lane decisions made after Attempt-start handling has concluded."""

    async def test_uncertain_start_reports_hold_before_waiting_for_shutdown(
        self,
    ) -> None:
        """A start that may have committed must stop admission visibly.

        The operator event establishes the reason before the status board
        announces the hold, and the lane then remains blocked until shutdown.
        """

        effect_order: list[str] = []
        lane_status = ObservedLaneStatus(
            wait_for_explicit_shutdown=True,
            effect_order=effect_order,
        )

        selected_job = asyncio.create_task(
            run_selected_job_with_lifecycle_outcome(
                StartReconciliationNeeded(PROVIDER_ATTEMPT_KEY),
                status_board=lane_status,
                event_logging_snapshot=(
                    event_logging_that_records_reconciliation(effect_order)
                ),
            )
        )
        try:
            await lane_status.hold_status_published.wait()

            self.assertFalse(selected_job.done())
            self.assertIs(
                lane_status.hold_status,
                ProviderHoldStatus.RECONCILIATION,
            )
            self.assertEqual(
                effect_order,
                ["reconciliation event emitted", "hold status published"],
            )
        finally:
            lane_status.stop_event.set()
            decision = await selected_job

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)

    async def test_invalid_start_response_holds_lane_for_reconciliation(
        self,
    ) -> None:
        """An untrusted start response cannot establish authoritative Attempt state."""

        evidence = InvalidStartResponseEvidence(
            reason="schema_id",
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("invalid_start_response:schema_id", reconciliation=evidence),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)

    async def test_start_conflict_holds_lane_for_attempt_conflict(self) -> None:
        """A confirmed competing Attempt receives its distinct conflict hold."""

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            StartConflict(PROVIDER_ATTEMPT_KEY),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.ATTEMPT_CONFLICT)

    async def test_proven_undelivered_start_marks_feed_unavailable_and_retries(
        self,
    ) -> None:
        """Proven non-commit leaves no Attempt requiring reconciliation.

        The lane instead withdraws feed readiness and paces with its stop
        authority before asking feed traversal to recover Server A.
        """

        pacing_calls: list[tuple[asyncio.Event | None, float]] = []

        async def pace(interrupt: asyncio.Event | None, interval: float) -> bool:
            pacing_calls.append((interrupt, interval))
            return False

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            StartNotDelivered(),
            status_board=lane_status,
            pace=pace,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING,
        )
        self.assertIs(lane_status.feed_available, False)
        self.assertIsNone(lane_status.hold_status)
        self.assertEqual(pacing_calls, [(lane_status.stop_event, 5.0)])

    async def test_stale_selection_leaves_lane_free_to_continue(self) -> None:
        """A Job lost before Attempt admission leaves no mutation to reconcile."""

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            StaleSelection(),
            status_board=lane_status,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertIsNone(lane_status.hold_status)

    async def test_existing_attempt_leaves_lane_free_to_continue(
        self,
    ) -> None:
        """A replayed active Attempt is yielded to continual reconciliation.

        The selected-Job lane releases this candidate and continues traversal
        rather than claiming the earlier Attempt as its own work.
        """

        outcome = ExistingInProgress(
            AttemptStartReceipt(
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref="execution_attempt:sha256:" + "5" * 64,
                started_at=datetime(2026, 8, 21, tzinfo=UTC),
                disposition=StartDisposition.REPLAYED_IN_PROGRESS,
            )
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            outcome,
            status_board=lane_status,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertIsNone(lane_status.hold_status)


if __name__ == "__main__":
    unittest.main()
