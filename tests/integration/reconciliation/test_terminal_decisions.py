"""Test decisions made when reporting a completed Attempt is uncertain.

The provider may have a valid analysis result yet still be unable to establish
whether the API accepted the final completion request. These tests supply that
delivery evidence directly. They check when the analysis lane must remain held
for reconciliation and when forced shutdown may return ``EXIT_FAILURE`` without
recording a hold. Forced shutdown is allowed to interrupt request delivery;
pure delivery uncertainty is therefore treated differently from an API
contradiction or protocol failure. No terminal request is sent here.
"""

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

from selected_job_fixtures import (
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
    async def test_uncertain_completion_returns_to_continual_recovery(self) -> None:
        """Release an unresolved Attempt instead of holding its worker.

        Scenario: The provider sent a completion request but has no trustworthy
        answer proving whether the API committed it. The API can later show
        either a terminal Attempt or an in-progress Attempt.

        Expected behavior: The selected-Job operation releases its claim and
        continues feed traversal. Continual recovery can then inspect the API's
        durable state and fail the Attempt only if it is still in progress.
        This test supplies the delivery result directly instead of sending the
        completion request.
        """

        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _completion_reconciliation(
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            ),
            status_board=lane_status,
        )

        self.assertIs(
            decision,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertIsNone(lane_status.hold_status)

    async def test_terminal_transport_fault_propagates_without_a_hold(self) -> None:
        """Keep a local delivery fault distinct from an API contradiction."""

        evidence = _completion_reconciliation(
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
        )
        lane_status = ObservedLaneStatus()

        with self.assertRaises(FatalRunError) as raised:
            await run_selected_job_with_lifecycle_error(
                FatalRunError(
                    "provider_complete_delivery_exception",
                    reconciliation=evidence,
                ),
                status_board=lane_status,
            )

        self.assertEqual(
            raised.exception.reason,
            "provider_complete_delivery_exception",
        )
        self.assertEqual(raised.exception.reconciliation, evidence)
        self.assertIsNone(lane_status.hold_status)

    async def test_forced_shutdown_exits_without_hold_for_commit_uncertainty(
        self,
    ) -> None:
        """Exit without adding a hold for pure delivery uncertainty at shutdown.

        Scenario: Forced shutdown is already in progress when terminal delivery
        fails. The provider knows only that the completion request may have
        committed; it has no separate API protocol failure to report.

        Expected behavior: The analysis lane returns ``EXIT_FAILURE`` without
        recording a reconciliation hold. This test establishes only that
        forced-shutdown decision; it does not test a later retry or recovery
        mechanism.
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

    async def test_forced_shutdown_does_not_hold_returned_commit_uncertainty(
        self,
    ) -> None:
        """Do not begin a hold after forced shutdown has selected process exit."""

        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        lane_status = ObservedLaneStatus()

        decision = await run_selected_job_with_lifecycle_outcome(
            _completion_reconciliation(
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
            ),
            status_board=lane_status,
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(decision, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIsNone(lane_status.hold_status)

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
