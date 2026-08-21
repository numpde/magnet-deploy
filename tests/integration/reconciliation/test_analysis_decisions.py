"""Prove how selected-Job analysis uncertainty affects its lane."""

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
    IMPLEMENTATION_REF,
    PROVIDER_ATTEMPT_KEY,
    run_selected_job_with_error,
    run_selected_job_with_outcome,
)


def _analysis_evidence(
    reason: AnalysisReconciliationReason,
) -> AnalysisReconciliationNeeded:
    return AnalysisReconciliationNeeded(
        reason=reason,
        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
    )


class AnalysisDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_indeterminate_analysis_selects_reconciliation_hold(self) -> None:
        disposition, status = await run_selected_job_with_outcome(
            _analysis_evidence(AnalysisReconciliationReason.INDETERMINATE)
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )

    async def test_fatal_processor_evidence_selects_reconciliation_hold(self) -> None:
        evidence = _analysis_evidence(
            AnalysisReconciliationReason.PROCESSOR_EXCEPTION
        )

        disposition, status = await run_selected_job_with_error(
            FatalRunError("analysis_processor_exception", reconciliation=evidence)
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )


if __name__ == "__main__":
    unittest.main()
