"""Prove when terminal uncertainty is replay-safe and when it holds the lane."""

from __future__ import annotations

import asyncio
import unittest

from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.provider_protocol import ProviderProtocolFailureReason
from magnet_provider.run_outcome import (
    CompleteReconciliationNeeded,
    FatalRunError,
    TerminalReconciliationReason,
)

from reconciliation.selected_job_fixtures import (
    EXECUTION_ATTEMPT_REF,
    PROVIDER_ATTEMPT_KEY,
    TERMINAL_COMMAND_SHA256,
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_error,
    run_selected_job_with_lifecycle_outcome,
)


def _completion_reconciliation(
    reason: TerminalReconciliationReason,
) -> CompleteReconciliationNeeded:
    return CompleteReconciliationNeeded(
        reason=reason,
        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        terminal_command_sha256=TERMINAL_COMMAND_SHA256,
    )


class TerminalDecisionTests(unittest.IsolatedAsyncioTestCase):
    """Lane decisions after an exact completion command has been prepared."""

    async def test_uncertain_completion_holds_lane_for_reconciliation(self) -> None:
        """Possible completion commit blocks further lane work during normal service."""

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _completion_reconciliation(
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            ),
            status_board=lane_status,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)

    async def test_forced_shutdown_does_not_hold_replay_safe_uncertainty(
        self,
    ) -> None:
        """Forced shutdown exits directly for pure terminal-delivery uncertainty.

        This exception is limited to exact terminal evidence without a
        contradictory protocol failure; normal service still enters a hold.
        """

        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = _completion_reconciliation(
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("terminal_delivery_exception", reconciliation=evidence),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIsNone(lane_status.hold_status)

    async def test_forced_shutdown_still_holds_mismatched_terminal_evidence(
        self,
    ) -> None:
        """A missing Attempt is contradictory evidence, not delivery uncertainty."""

        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = _completion_reconciliation(
            TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("terminal_delivery_exception", reconciliation=evidence),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)

    async def test_forced_shutdown_still_holds_protocol_failure_evidence(
        self,
    ) -> None:
        """A protocol failure prevents terminal evidence from being replay-safe."""

        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = CompleteReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256=TERMINAL_COMMAND_SHA256,
            protocol_failure_reason=(
                ProviderProtocolFailureReason.AUTHENTICATION_FAILED
            ),
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("terminal_delivery_exception", reconciliation=evidence),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)


if __name__ == "__main__":
    unittest.main()
