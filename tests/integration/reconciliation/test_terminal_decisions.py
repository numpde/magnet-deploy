"""Test terminal contradictions that still require a hold during shutdown."""

from __future__ import annotations

import asyncio
import unittest

from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.provider_protocol import ProviderProtocolFailureReason
from magnet_provider.run_outcome import (
    CompleteReconciliationNeeded,
    FatalRunError,
    TerminalDeliveryEvidenceReason,
)

from selected_job_fixtures import (
    EXECUTION_ATTEMPT_REF,
    PROVIDER_ATTEMPT_KEY,
    TERMINAL_COMMAND_SHA256,
    ObservedLaneStatus,
    run_selected_job_with_lifecycle_error,
)


class TerminalDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_forced_shutdown_still_holds_not_found_terminal_evidence(
        self,
    ) -> None:
        """Keep the hold when the API reports that the Attempt is missing.

        Scenario: Forced shutdown is already in progress when ``run_one``
        raises a fatal error carrying evidence that the API could not find the
        Attempt expected by the completion command. That disagreement is not
        pure request-delivery uncertainty.

        Expected behavior: The analysis lane records the reconciliation hold
        and returns ``EXIT_FAILURE`` when the fixture releases it. The test
        supplies the already-classified evidence object; it does not call or
        parse the API.
        """

        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = CompleteReconciliationNeeded(
            reason=TerminalDeliveryEvidenceReason.EXECUTION_ATTEMPT_NOT_FOUND,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256=TERMINAL_COMMAND_SHA256,
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("terminal_delivery_exception", evidence=evidence),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)

    async def test_forced_shutdown_still_holds_protocol_failure_evidence(
        self,
    ) -> None:
        """Keep the hold when terminal delivery also failed authentication.

        Scenario: Forced shutdown is already in progress when ``run_one``
        raises a fatal error carrying both possible-commit evidence and an
        authentication-failure classification. That is more than pure
        request-delivery uncertainty.

        Expected behavior: The analysis lane records the reconciliation hold
        and returns ``EXIT_FAILURE`` when the fixture releases it. This test
        supplies the classified failure; it does not perform authentication.
        """

        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = CompleteReconciliationNeeded(
            reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256=TERMINAL_COMMAND_SHA256,
            protocol_failure_reason=(
                ProviderProtocolFailureReason.AUTHENTICATION_FAILED
            ),
        )
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_error(
            FatalRunError("terminal_delivery_exception", evidence=evidence),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(lane_status.hold_status, ProviderHoldStatus.RECONCILIATION)


if __name__ == "__main__":
    unittest.main()
