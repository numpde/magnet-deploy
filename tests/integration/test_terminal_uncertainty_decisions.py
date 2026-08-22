"""Test selected-Job decisions for unresolved terminal delivery."""

from __future__ import annotations

import asyncio
import unittest

from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.run_outcome import (
    CompleteDeliveryUncertainty,
    FatalRunError,
    TerminalDeliveryEvidenceReason,
)

from selected_job_fixtures import (
    EXECUTION_ATTEMPT_REF,
    PROVIDER_ATTEMPT_KEY,
    TERMINAL_COMMAND_SHA256,
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_error,
    run_selected_job_with_lifecycle_outcome,
)


def _completion_uncertainty() -> CompleteDeliveryUncertainty:
    return CompleteDeliveryUncertainty(
        reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        terminal_command_sha256=TERMINAL_COMMAND_SHA256,
    )


class TerminalUncertaintyDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_returned_uncertainty_restores_readiness_and_continues(self) -> None:
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _completion_uncertainty(),
            status_board=lane_status,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertIs(lane_status.terminal_redelivery_active, False)
        self.assertIsNone(lane_status.hold_status)

    async def test_transport_fault_propagates_without_a_hold(self) -> None:
        evidence = _completion_uncertainty()
        lane_status = ObservedLaneStatus()

        with self.assertRaises(FatalRunError) as raised:
            await run_selected_job_with_lifecycle_error(
                FatalRunError(
                    "provider_complete_delivery_exception",
                    evidence=evidence,
                ),
                status_board=lane_status,
            )

        self.assertIs(raised.exception.evidence, evidence)
        self.assertIsNone(lane_status.hold_status)

    async def test_forced_shutdown_exits_for_fatal_uncertainty(self) -> None:
        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError(
                "terminal_delivery_exception",
                evidence=_completion_uncertainty(),
            ),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIsNone(lane_status.hold_status)

    async def test_forced_shutdown_exits_for_returned_uncertainty(self) -> None:
        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _completion_uncertainty(),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIsNone(lane_status.hold_status)


if __name__ == "__main__":
    unittest.main()
