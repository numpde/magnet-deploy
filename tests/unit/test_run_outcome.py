"""Prove the selected-Job run-result contract independently of execution."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
import unittest

from magnet_provider.attempt_start import AttemptStartReceipt, StartDisposition
from magnet_provider.run_outcome import (
    AttemptExpired,
    AttemptStateContradiction,
    CompleteDeliveryUncertainty,
    ExistingInProgress,
    ExistingTerminal,
    FailDeliveryUncertainty,
    FatalRunError,
    JobCancelled,
    RunOutcomeError,
    StartConflict,
    TerminalDeliveryEvidenceReason,
    TerminalHandoffAccepted,
    is_authoritative_terminal_outcome,
    is_terminal_delivery_uncertainty,
)


_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
_COMMAND_SHA256 = "sha256:" + "3" * 64


class RunOutcomeTests(unittest.TestCase):
    def test_enum_vocabularies_are_closed(self) -> None:
        self.assertEqual(
            [(item.name, item.value) for item in TerminalDeliveryEvidenceReason],
            [
                ("DELIVERY_PROVEN_NOT_COMMITTED", "delivery_proven_not_committed"),
                ("DELIVERY_COMMIT_POSSIBLE", "delivery_commit_possible"),
            ],
        )

    def test_api_observation_is_terminal_but_local_handoff_is_not(self) -> None:
        for outcome in (JobCancelled(_ATTEMPT_KEY, _ATTEMPT_REF), AttemptExpired(_ATTEMPT_KEY, _ATTEMPT_REF)):
            self.assertTrue(is_authoritative_terminal_outcome(outcome))
        accepted = TerminalHandoffAccepted(_ATTEMPT_KEY, _ATTEMPT_REF, _COMMAND_SHA256, "complete")
        self.assertFalse(is_authoritative_terminal_outcome(accepted))
        self.assertFalse(hasattr(accepted, "committed_at"))
        self.assertFalse(hasattr(accepted, "analysis_result_ref"))

    def test_terminal_delivery_uncertainty_membership_is_exact(self) -> None:
        facts = {
            "provider_attempt_key": _ATTEMPT_KEY,
            "execution_attempt_ref": _ATTEMPT_REF,
            "terminal_command_sha256": _COMMAND_SHA256,
        }
        complete = CompleteDeliveryUncertainty(
            reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
            **facts,
        )
        failed = FailDeliveryUncertainty(
            reason=(
                TerminalDeliveryEvidenceReason.DELIVERY_PROVEN_NOT_COMMITTED
            ),
            **facts,
        )
        self.assertTrue(is_terminal_delivery_uncertainty(complete))
        self.assertTrue(is_terminal_delivery_uncertainty(failed))

        class CompleteSubclass(CompleteDeliveryUncertainty):
            pass

        self.assertFalse(
            is_terminal_delivery_uncertainty(
                CompleteSubclass(reason=complete.reason, **facts)
            )
        )
        self.assertFalse(is_terminal_delivery_uncertainty(object()))

    def test_replayed_start_dispositions_are_exact(self) -> None:
        receipt = self._receipt(StartDisposition.REPLAYED_IN_PROGRESS)
        outcome = ExistingInProgress(receipt)
        self.assertIs(outcome.start_receipt, receipt)
        with self.assertRaises(FrozenInstanceError):
            outcome.start_receipt = receipt

        ExistingTerminal(self._receipt(StartDisposition.REPLAYED_SUCCEEDED))
        ExistingTerminal(self._receipt(StartDisposition.REPLAYED_FAILED))
        ExistingTerminal(self._receipt(StartDisposition.REPLAYED_EXPIRED))
        for carrier, disposition, reason in (
            (
                ExistingInProgress,
                StartDisposition.FRESH_IN_PROGRESS,
                "existing_in_progress_receipt",
            ),
            (
                ExistingTerminal,
                StartDisposition.REPLAYED_IN_PROGRESS,
                "existing_terminal_receipt",
            ),
        ):
            with self.subTest(carrier=carrier.__name__):
                with self.assertRaises(RunOutcomeError) as caught:
                    carrier(self._receipt(disposition))
                self.assertEqual(caught.exception.reason, reason)

    def test_terminal_evidence_rejects_mixed_states(self) -> None:
        for result_type in (CompleteDeliveryUncertainty, FailDeliveryUncertainty):
            with self.subTest(result_type=result_type.__name__):
                with self.assertRaises(RunOutcomeError) as caught:
                    result_type(
                        reason="execution_attempt_not_found",
                        provider_attempt_key=_ATTEMPT_KEY,
                        execution_attempt_ref=_ATTEMPT_REF,
                        terminal_command_sha256=_COMMAND_SHA256,
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "terminal_delivery_uncertainty_reason",
                )

        with self.assertRaises(RunOutcomeError) as caught:
            AttemptStateContradiction(
                provider_attempt_key=_ATTEMPT_KEY,
                execution_attempt_ref=_ATTEMPT_REF,
                attempt_state="in_progress",
                job_state="open",
            )
        self.assertEqual(caught.exception.reason, "attempt_state_contradiction_shape")

    def test_attempt_state_contradiction_derives_one_closed_reason(self) -> None:
        missing = AttemptStateContradiction(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
        )
        self.assertEqual(missing.reason, "attempt_not_found")

        for attempt_state in ("succeeded", "failed"):
            for job_state in ("open", "closed", "cancelled"):
                with self.subTest(
                    attempt_state=attempt_state,
                    job_state=job_state,
                ):
                    contradiction = AttemptStateContradiction(
                        provider_attempt_key=_ATTEMPT_KEY,
                        execution_attempt_ref=_ATTEMPT_REF,
                        attempt_state=attempt_state,
                        job_state=job_state,
                    )
                    self.assertEqual(
                        contradiction.reason,
                        f"attempt_{attempt_state}_job_{job_state}",
                    )

        for attempt_state, job_state in (
            (None, "open"),
            ("succeeded", None),
            ("in_progress", "open"),
            ("succeeded", "unknown"),
        ):
            with self.subTest(
                attempt_state=attempt_state,
                job_state=job_state,
            ):
                with self.assertRaises(RunOutcomeError) as caught:
                    AttemptStateContradiction(
                        provider_attempt_key=_ATTEMPT_KEY,
                        execution_attempt_ref=_ATTEMPT_REF,
                        attempt_state=attempt_state,
                        job_state=job_state,
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "attempt_state_contradiction_shape",
                )

    def test_evidence_and_identity_fields_fail_closed(self) -> None:
        cases = (
            (lambda: AttemptExpired("", _ATTEMPT_REF), "provider_attempt_key"),
            (lambda: JobCancelled("", _ATTEMPT_REF), "provider_attempt_key"),
            (lambda: StartConflict(""), "provider_attempt_key"),
            (
                lambda: AttemptExpired(_ATTEMPT_KEY, "bad"),
                "execution_attempt_ref",
            ),
            (
                lambda: JobCancelled(_ATTEMPT_KEY, "bad"),
                "execution_attempt_ref",
            ),
            (
                lambda: CompleteDeliveryUncertainty(
                    reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
                    provider_attempt_key=_ATTEMPT_KEY,
                    execution_attempt_ref=_ATTEMPT_REF,
                    terminal_command_sha256="bad",
                ),
                "terminal_command_sha256",
            ),
        )
        for construct, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(RunOutcomeError) as caught:
                    construct()
                self.assertEqual(caught.exception.reason, reason)

    def test_fatal_error_retains_only_valid_evidence(self) -> None:
        evidence = AttemptStateContradiction(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
        )
        error = FatalRunError("attempt_observation_failed", evidence=evidence)
        self.assertEqual(error.reason, "attempt_observation_failed")
        self.assertIs(error.evidence, evidence)
        self.assertEqual(str(error), "run one stopped: attempt_observation_failed")

        for construct, reason in (
            (lambda: FatalRunError("Invalid reason"), "fatal_reason"),
            (
                lambda: FatalRunError(
                    "attempt_observation_failed",
                    evidence=object(),
                ),
                "fatal_evidence_type",
            ),
        ):
            with self.subTest(reason=reason):
                with self.assertRaises(RunOutcomeError) as caught:
                    construct()
                self.assertEqual(caught.exception.reason, reason)

    @staticmethod
    def _receipt(disposition: StartDisposition) -> AttemptStartReceipt:
        return AttemptStartReceipt(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            started_at=datetime(2026, 1, 1, tzinfo=UTC),
            disposition=disposition,
        )


if __name__ == "__main__":
    unittest.main()
