"""Test feed decisions after analysis leaves an API Attempt unfinished."""

from __future__ import annotations

import unittest

from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.run_outcome import (
    AttemptRecoveryPending,
    FatalRunError,
)

from selected_job_fixtures import (
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_error,
    run_selected_job_with_lifecycle_outcome,
)


class AnalysisDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_unfinished_attempt_is_released_to_continual_recovery(self) -> None:
        """Let recovery close an Attempt that analysis could not finish.

        The supplied result means analysis produced no trustworthy terminal
        outcome after the API created the Attempt. The selected-Job operation
        does not invent a result or hold the worker; it releases ownership and
        lets feed traversal continue while continual recovery closes the
        unfinished Attempt.
        """

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            AttemptRecoveryPending(),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
        self.assertIsNone(lane_status.hold_status)

    async def test_processor_failure_exits_without_a_reconciliation_hold(self) -> None:
        """Keep a provider fault distinct from contradictory API evidence.

        The supplied failure says the provider's processor broke after the API
        created the Attempt. That is a process failure, not evidence that the
        API and provider disagree about durable state. The operation exits and
        leaves no reconciliation hold for an operator to clear.
        """

        lane_status = ObservedLaneStatus()

        with self.assertRaises(FatalRunError) as raised:
            await run_selected_job_with_lifecycle_error(
                FatalRunError("analysis_processor_exception"),
                status_board=lane_status,
            )

        self.assertEqual(raised.exception.reason, "analysis_processor_exception")
        self.assertIsNone(raised.exception.reconciliation)
        self.assertIsNone(lane_status.hold_status)


if __name__ == "__main__":
    unittest.main()
