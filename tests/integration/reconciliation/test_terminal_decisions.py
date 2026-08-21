"""Prove how selected-Job terminal uncertainty affects its lane."""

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
    IMPLEMENTATION_REF,
    PROVIDER_ATTEMPT_KEY,
    TERMINAL_COMMAND_SHA256,
    run_selected_job_with_error,
    run_selected_job_with_outcome,
)


def _complete_evidence(
    reason: TerminalReconciliationReason,
) -> CompleteReconciliationNeeded:
    return CompleteReconciliationNeeded(
        reason=reason,
        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        terminal_command_sha256=TERMINAL_COMMAND_SHA256,
    )


class TerminalDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_uncertain_completion_selects_reconciliation_hold(self) -> None:
        disposition, status = await run_selected_job_with_outcome(
            _complete_evidence(TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE)
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )

    async def test_forced_shutdown_does_not_hold_replay_safe_uncertainty(
        self,
    ) -> None:
        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = _complete_evidence(
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
        )

        disposition, status = await run_selected_job_with_error(
            FatalRunError("terminal_delivery_exception", reconciliation=evidence),
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(status.calls, [])

    async def test_forced_shutdown_still_holds_mismatched_terminal_evidence(
        self,
    ) -> None:
        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        evidence = _complete_evidence(
            TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
        )

        disposition, status = await run_selected_job_with_error(
            FatalRunError("terminal_delivery_exception", reconciliation=evidence),
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )

    async def test_forced_shutdown_still_holds_protocol_failure_evidence(
        self,
    ) -> None:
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

        disposition, status = await run_selected_job_with_error(
            FatalRunError("terminal_delivery_exception", reconciliation=evidence),
            forced_shutdown=forced_shutdown,
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )


if __name__ == "__main__":
    unittest.main()
