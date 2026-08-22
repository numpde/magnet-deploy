"""Test the hold caused by authoritative API state contradiction."""

from __future__ import annotations

import unittest

from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import AttemptStateContradiction, FatalRunError

from selected_job_fixtures import (
    EXECUTION_ATTEMPT_REF,
    PROVIDER_ATTEMPT_KEY,
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_error,
)


class AttemptStateDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_fresh_attempt_holds_for_reconciliation(self) -> None:
        """Stop when the API no longer has the Attempt this operation started.

        The supplied evidence says the provider received a valid receipt for a
        fresh Attempt and then obtained an authoritative not-found response for
        that same Attempt. Continual recovery cannot close a record the API
        says does not exist, so normal Job processing must remain stopped while
        an operator investigates the contradictory durable facts.
        """

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError(
                "attempt_state_contradiction:attempt_not_found",
                evidence=AttemptStateContradiction(
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                ),
            ),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)


if __name__ == "__main__":
    unittest.main()
