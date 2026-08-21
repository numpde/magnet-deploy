"""Prove which selected-Job start outcomes require a lane hold."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import unittest
from unittest.mock import patch

from magnet_provider.attempt_start import AttemptStartReceipt, StartDisposition
from magnet_provider.controller import SelectedJobDisposition
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_outcome import (
    FatalRunError,
    InvalidStartResponseEvidence,
    ExistingInProgress,
    StaleSelection,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
)

from reconciliation.selected_job_fixtures import (
    IMPLEMENTATION_REF,
    PROVIDER_ATTEMPT_KEY,
    RecordingStatusBoard,
    run_selected_job_with_error,
    run_selected_job_with_outcome,
)


class StartDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconciliation_event_and_status_precede_stop_wait(self) -> None:
        effects: list[str] = []
        loaded = ProviderEventLogging.load()
        event_logging = ProviderEventLogging(
            _destinations={
                **loaded._destinations,
                _events.ReconciliationRequired: lambda _message: effects.append(
                    "event"
                ),
            }
        )
        status = RecordingStatusBoard(
            release_hold=False,
            ordered_effects=effects,
        )

        with patch(
            "magnet_provider.controller.ProviderEventLogging.load",
            return_value=event_logging,
        ):
            operation = asyncio.create_task(
                run_selected_job_with_outcome(
                    StartReconciliationNeeded(PROVIDER_ATTEMPT_KEY),
                    status_board=status,
                )
            )
            try:
                await status.hold_published.wait()
                self.assertFalse(operation.done())
                self.assertEqual(effects, ["event", "status"])
            finally:
                status.stop_event.set()
                disposition, returned_status = await operation

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(returned_status, status)

    async def test_uncertain_start_selects_reconciliation_hold(self) -> None:
        disposition, status = await run_selected_job_with_outcome(
            StartReconciliationNeeded(PROVIDER_ATTEMPT_KEY)
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )

    async def test_fatal_invalid_start_evidence_selects_reconciliation_hold(
        self,
    ) -> None:
        evidence = InvalidStartResponseEvidence(
            reason="schema_id",
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
        )

        disposition, status = await run_selected_job_with_error(
            FatalRunError("invalid_start_response:schema_id", reconciliation=evidence)
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.RECONCILIATION)],
        )

    async def test_start_conflict_selects_attempt_conflict_hold(self) -> None:
        disposition, status = await run_selected_job_with_outcome(
            StartConflict(PROVIDER_ATTEMPT_KEY)
        )

        self.assertIs(disposition, SelectedJobDisposition.EXIT_FAILURE)
        self.assertEqual(
            status.calls,
            [("hold", IMPLEMENTATION_REF, ProviderHoldStatus.ATTEMPT_CONFLICT)],
        )

    async def test_proven_undelivered_start_returns_to_feed_recovery(self) -> None:
        pacing: list[tuple[asyncio.Event | None, float]] = []

        async def pace(interrupt: asyncio.Event | None, interval: float) -> bool:
            pacing.append((interrupt, interval))
            return False

        disposition, status = await run_selected_job_with_outcome(
            StartNotDelivered(),
            pace=pace,
        )

        self.assertIs(
            disposition,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING,
        )
        self.assertEqual(status.calls, [("feed", IMPLEMENTATION_REF, False)])
        self.assertEqual(pacing, [(status.stop_event, 5.0)])

    async def test_stale_selection_continues_without_a_hold(self) -> None:
        disposition, status = await run_selected_job_with_outcome(StaleSelection())

        self.assertIs(
            disposition,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertEqual(status.calls, [])

    async def test_existing_in_progress_attempt_continues_without_a_hold(
        self,
    ) -> None:
        outcome = ExistingInProgress(
            AttemptStartReceipt(
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref="execution_attempt:sha256:" + "5" * 64,
                started_at=datetime(2026, 8, 21, tzinfo=UTC),
                disposition=StartDisposition.REPLAYED_IN_PROGRESS,
            )
        )

        disposition, status = await run_selected_job_with_outcome(outcome)

        self.assertIs(
            disposition,
            SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertEqual(status.calls, [])


if __name__ == "__main__":
    unittest.main()
