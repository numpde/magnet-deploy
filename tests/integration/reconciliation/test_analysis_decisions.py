"""Show what the lane does when analysis cannot produce a reportable result."""

from __future__ import annotations

import unittest

from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import (
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    FatalRunError,
)

from reconciliation.selected_job_fixtures import (
    EXECUTION_ATTEMPT_REF,
    PROVIDER_ATTEMPT_KEY,
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_error,
    run_selected_job_with_lifecycle_outcome,
)


def _analysis_reconciliation(
    reason: AnalysisReconciliationReason,
) -> AnalysisReconciliationNeeded:
    return AnalysisReconciliationNeeded(
        reason=reason,
        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
    )


class AnalysisDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_indeterminate_analysis_holds_lane_for_reconciliation(self) -> None:
        """If analysis reports an indeterminate result, hold the lane.

        Server A already has an in-progress Attempt. The lane must not abandon
        it and process another Job.
        """

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _analysis_reconciliation(AnalysisReconciliationReason.INDETERMINATE),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)

    async def test_processor_failure_holds_lane_for_reconciliation(self) -> None:
        """If the processor raises after start, preserve Attempt identity and hold.

        The provider retains the Attempt details for reconciliation instead of
        retrying as though no Attempt had started.
        """

        evidence = _analysis_reconciliation(
            AnalysisReconciliationReason.PROCESSOR_EXCEPTION
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("analysis_processor_exception", reconciliation=evidence),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)


if __name__ == "__main__":
    unittest.main()
