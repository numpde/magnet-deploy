"""Test selected-Job decisions made before analysis can begin.

An Attempt is the API record that assigns one provider a particular piece of
work. The Job feed is an API-supplied page of Jobs that the provider may
consider. Each test supplies a result reached before the selected Job has a
new, usable Attempt; it does not perform the preceding API operations. The
tests check whether the provider may consider another Job from the same page,
must pause because API access failed, or must stop because the API reports a
durable conflict.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import unittest

from provider_core.attempt_response import AttemptAdmission
from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import (
    StartCommitUnresolved,
    ExistingInProgress,
    StaleSelection,
    StartConflict,
    StartNotDelivered,
    InputReadUnavailable,
)

from selected_job_fixtures import (
    PROVIDER_ATTEMPT_KEY,
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_outcome,
)


class StartDecisionTests(unittest.IsolatedAsyncioTestCase):

    async def test_input_retry_after_reaches_existing_lane_pacing(self):
        for floor, expected_interval in ((0, 5), (120, 150)):
            with self.subTest(floor=floor):
                waits = []
                lane_status = ObservedLaneStatus()

                async def pace(stop, interval):
                    self.assertIs(stop, lane_status.stop_event)
                    waits.append(interval)
                    return False

                decision = await run_selected_job_with_lifecycle_outcome(
                    InputReadUnavailable(floor), status_board=lane_status, pace=pace,
                )
                self.assertEqual(waits, [expected_interval])
                self.assertIs(
                    decision,
                    SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING,
                )

    async def test_unresolved_start_continues_without_a_hold(
        self,
    ) -> None:
        """Continue without a hold when Attempt start remains uncertain.

        Supplied scenario: The start command may have committed, but the
        selected-Job campaign established no usable Attempt receipt. The
        latest refusal advises waiting at least 120 seconds before retrying.

        Behavior under test: The selected-Job decision publishes no hold and
        honors the server delay before allowing the current traversal to
        consider another Job. Ownership
        release is proved at its own boundary. This does not establish that
        the uncertain Attempt will execute or be recovered automatically.
        """

        lane_status = ObservedLaneStatus()
        waits = []

        async def pace(stop, interval):
            self.assertIs(stop, lane_status.stop_event)
            waits.append(interval)
            return False


        decision = await run_selected_job_with_lifecycle_outcome(
            StartCommitUnresolved(120),
            status_board=lane_status, pace=pace,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertIsNone(lane_status.hold_status)
        self.assertEqual(waits, [150])

    async def test_start_conflict_holds_lane_for_attempt_conflict(self) -> None:
        """Stop when the API reports a conflicting Attempt start.

        Scenario: The API rejects the start because the request conflicts with
        Attempt state it already holds for the selected Job.

        Expected behavior: The analysis lane records the specific
        Attempt-conflict hold, rather than a generic reconciliation hold, and
        returns ``EXIT_FAILURE``. The fixture releases the hold immediately.
        """

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            StartConflict(PROVIDER_ATTEMPT_KEY),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.ATTEMPT_CONFLICT)

    async def test_proven_undelivered_start_paces_with_feed_recovery_pending(
        self,
    ) -> None:
        """Pause before continuing when start was definitely not committed.

        Scenario: The provider knows the API did not commit the Attempt-start
        request. There is no uncertain Attempt to reconcile, but the failed
        request shows that API access is currently unavailable. Attempt start
        and Job-feed reads use the same API client, so feed availability must
        also be withdrawn. The refusal advises a 120-second retry floor.

        Expected behavior: The provider marks feed access unavailable, waits
        once using the lane's stop signal and configured polling interval, and
        keeps any Jobs already fetched in this traversal. Only a later request
        for another feed page may mark feed access available again.
        """

        pacing_calls: list[tuple[asyncio.Event | None, float]] = []

        async def pace(interrupt: asyncio.Event | None, interval: float) -> bool:
            pacing_calls.append((interrupt, interval))
            return False

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            StartNotDelivered(120),
            status_board=lane_status,
            pace=pace,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING,
        )
        self.assertIs(lane_status.feed_available, False)
        self.assertIsNone(lane_status.hold_status)
        self.assertEqual(pacing_calls, [(lane_status.stop_event, 150.0)])

    async def test_stale_selection_leaves_lane_free_to_continue(self) -> None:
        """Continue when the selected Job disappeared before Attempt start.

        Scenario: The selected Job is no longer eligible for Attempt start.
        No Attempt was created and no uncertain mutation remains.

        Expected behavior: The provider places no hold and allows the current
        feed traversal to consider another already-fetched Job.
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
        """Do not adopt an Attempt that was already in progress.

        Scenario: Starting the selected Job returns the API's existing
        in-progress Attempt rather than creating a new one. This selected-Job
        operation cannot establish that it created the Attempt, so it must
        not run analysis.

        Expected behavior: The provider neither holds nor waits here and lets
        the feed traversal consider another already-fetched Job. After this
        operation releases the claim that prevents two local tasks from acting
        on the same Attempt, it makes no promise of automatic execution or
        recovery for the skipped Attempt.
        """

        outcome = ExistingInProgress(
            AttemptAdmission(
                execution_attempt_ref="execution_attempt:sha256:" + "5" * 64,
                job_ref="job:fixture", analysis_kind_ref="fixture_analysis", provider_ref="provider:fixture",
                state="in_progress", replayed=True, started_at=datetime(2026, 8, 21, tzinfo=UTC),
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
