"""Test decisions made after the API has recorded an Attempt.

At this point the API has an in-progress Attempt. These tests supply either an
indeterminate analysis outcome or a classified analysis failure. Neither tells
the provider the Attempt's authoritative final state. The tests check that the
lane records reconciliation status and returns ``EXIT_FAILURE``. No model is
run here.
"""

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
        """Stop when analysis ends without a trustworthy result.

        Scenario: The API already has an in-progress Attempt, but analysis did
        not establish whether that Attempt should succeed or fail. Continuing
        to another Job would leave the existing Attempt unresolved.

        Expected behavior: The analysis lane enters the reconciliation hold
        and returns ``EXIT_FAILURE`` when the fixture releases it. The analysis
        itself is not run by this test.
        """

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _analysis_reconciliation(AnalysisReconciliationReason.INDETERMINATE),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)

    async def test_processor_failure_holds_lane_for_reconciliation(self) -> None:
        """Hold a processor-exception classification after Attempt start.

        Scenario: The supplied result classifies the unresolved analysis as a
        processor exception after the API has recorded the Attempt. It carries
        no trustworthy scientific outcome for the provider to send.

        Expected behavior: The analysis lane enters the reconciliation hold
        and returns ``EXIT_FAILURE`` when the fixture releases it. The test
        supplies the classification directly; no processor runs here.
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
