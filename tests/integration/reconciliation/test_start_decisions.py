"""Show what the lane does after trying to start an Attempt."""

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
    async def test_uncertain_start_reports_hold_before_waiting_for_shutdown(
        self,
    ) -> None:
        """If Server A may have created the Attempt, hold the lane.

        The provider records a reconciliation event before changing the lane
        status to held. It then waits for the lane's stop signal.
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
        """If Server A returns a malformed start response, hold the lane.

        The response cannot establish which Attempt state Server A accepted.
        The lane enters reconciliation hold instead of processing another Job.
        """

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
        """If Server A confirms a conflicting Attempt, publish a conflict hold.

        Use the Attempt-conflict status, not the reconciliation status used for
        an unanswered start request.
        """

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
        """If Server A proves it created no Attempt, return to the feed.

        There is nothing to reconcile and no hold. Mark this lane's feed
        unavailable, wait one poll interval, then continue feed traversal.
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
        """If the Job disappears before start, continue with another Job.

        No Attempt was created, so there is nothing to reconcile.
        """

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
        """If Server A returns a previously created Attempt, leave it to cleanup.

        The continual cleanup scan owns that Attempt. This lane neither adopts
        it nor runs analysis for it; feed traversal continues.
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
