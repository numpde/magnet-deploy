"""Prove the selected-Job run-result contract independently of execution."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from datetime import UTC, datetime
from typing import get_args
import unittest

from magnet_provider.attempt_outcome import AttemptCompleteReceipt, AttemptFailReceipt
from magnet_provider.attempt_start import AttemptStartReceipt, StartDisposition
from magnet_provider.provider_protocol import ProviderProtocolFailureReason
from magnet_provider.run_outcome import (
    _TERMINAL_RECONCILIATION_EVIDENCE_TYPES,
    AnalysisProcessorUnavailable,
    AttemptRecoveryPending,
    AttemptExpired,
    AttemptObservationGapExpired,
    AttemptStateContradiction,
    AuthoritativeTerminalOutcome,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    ExistingInProgress,
    ExistingTerminal,
    FailReconciliationNeeded,
    FatalRunError,
    InputReadUnavailable,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    JobCancelled,
    ReconciliationEvidence,
    RunOneOutcome,
    RunOutcomeError,
    SelectionNotAdmitted,
    StaleSelection,
    StartCommitUnresolved,
    StartConflict,
    StartNotDelivered,
    TerminalCommandOutcome,
    TerminalReconciliationEvidence,
    TerminalReconciliationReason,
    is_authoritative_terminal_outcome,
    is_terminal_reconciliation_evidence,
)


_ATTEMPT_KEY = "magnet-provider.v1:" + "1" * 64
_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
_COMMAND_SHA256 = "sha256:" + "3" * 64


def _union_members(alias: object) -> frozenset[object]:
    """Return one closed union's members without assigning meaning to order."""

    members = get_args(alias)
    if not members:
        raise AssertionError(f"expected a concrete union alias: {alias!r}")
    if len(members) != len(set(members)):
        raise AssertionError(f"union alias repeats a member: {alias!r}")
    return frozenset(members)


class RunOutcomeTests(unittest.TestCase):
    def test_enum_vocabularies_are_closed(self) -> None:
        self.assertEqual(
            [(item.name, item.value) for item in TerminalReconciliationReason],
            [
                ("EXECUTION_ATTEMPT_NOT_FOUND", "execution_attempt_not_found"),
                ("EXECUTION_ATTEMPT_CONFLICT", "execution_attempt_conflict"),
                ("DELIVERY_PROVEN_NOT_COMMITTED", "delivery_proven_not_committed"),
                ("DELIVERY_COMMIT_POSSIBLE", "delivery_commit_possible"),
            ],
        )

    def test_carrier_fields_are_exact(self) -> None:
        expected_fields = {
            ExistingInProgress: ("start_receipt",),
            ExistingTerminal: ("start_receipt",),
            SelectionNotAdmitted: (),
            StaleSelection: (),
            InputReadUnavailable: (),
            AnalysisProcessorUnavailable: (),
            AttemptObservationGapExpired: (),
            AttemptRecoveryPending: (),
            AttemptExpired: ("provider_attempt_key", "execution_attempt_ref"),
            JobCancelled: ("provider_attempt_key", "execution_attempt_ref"),
            StartConflict: ("provider_attempt_key",),
            StartNotDelivered: (),
            StartCommitUnresolved: (),
            CompleteReconciliationNeeded: (
                "reason",
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
                "protocol_failure_reason",
            ),
            FailReconciliationNeeded: (
                "reason",
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
                "protocol_failure_reason",
            ),
            AttemptStateContradiction: (
                "provider_attempt_key",
                "execution_attempt_ref",
                "attempt_state",
                "job_state",
            ),
            InvalidCompleteResponseEvidence: (
                "reason",
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
            ),
            DriftingCompleteResponseEvidence: (
                "reason",
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
            ),
            InvalidFailResponseEvidence: (
                "reason",
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
            ),
            DriftingFailResponseEvidence: (
                "reason",
                "provider_attempt_key",
                "execution_attempt_ref",
                "terminal_command_sha256",
            ),
        }
        for carrier, names in expected_fields.items():
            with self.subTest(carrier=carrier.__name__):
                self.assertEqual(tuple(field.name for field in fields(carrier)), names)
                self.assertTrue(carrier.__dataclass_params__.frozen)
                self.assertEqual(carrier.__slots__, names)

    def test_union_membership_is_exact_and_compositional(self) -> None:
        authoritative_terminal = _union_members(AuthoritativeTerminalOutcome)
        self.assertEqual(
            authoritative_terminal,
            frozenset(
                {
                    AttemptCompleteReceipt,
                    AttemptFailReceipt,
                    AttemptExpired,
                    JobCancelled,
                }
            ),
        )

        terminal_reconciliation = _union_members(TerminalReconciliationEvidence)
        self.assertEqual(
            terminal_reconciliation,
            frozenset(
                {
                    CompleteReconciliationNeeded,
                    FailReconciliationNeeded,
                }
            ),
        )

        # These aliases describe semantic sets. Python may flatten or reorder
        # nested unions; neither behavior is part of the run-result contract.
        self.assertEqual(
            _union_members(TerminalCommandOutcome),
            authoritative_terminal | terminal_reconciliation,
        )

        reconciliation = _union_members(ReconciliationEvidence)
        self.assertEqual(
            reconciliation,
            terminal_reconciliation
            | frozenset(
                {
                    AttemptStateContradiction,
                    InvalidCompleteResponseEvidence,
                    DriftingCompleteResponseEvidence,
                    InvalidFailResponseEvidence,
                    DriftingFailResponseEvidence,
                }
            ),
        )

        self.assertEqual(
            _union_members(RunOneOutcome),
            authoritative_terminal
            | terminal_reconciliation
            | frozenset(
                {
                    ExistingInProgress,
                    ExistingTerminal,
                    SelectionNotAdmitted,
                    StaleSelection,
                    InputReadUnavailable,
                    AnalysisProcessorUnavailable,
                    AttemptObservationGapExpired,
                    AttemptRecoveryPending,
                    StartConflict,
                    StartNotDelivered,
                    StartCommitUnresolved,
                    AttemptStateContradiction,
                }
            ),
        )

    def test_authoritative_terminal_membership_is_exact_and_union_derived(self) -> None:
        complete = AttemptCompleteReceipt(
            execution_attempt_ref=_ATTEMPT_REF,
            analysis_result_ref="analysis_result:sha256:" + "4" * 64,
            committed_at=datetime(2026, 1, 1, tzinfo=UTC),
            replayed=False,
        )
        failed = AttemptFailReceipt(
            execution_attempt_ref=_ATTEMPT_REF,
            committed_at=datetime(2026, 1, 1, tzinfo=UTC),
            replayed=False,
        )
        cancelled = JobCancelled(_ATTEMPT_KEY, _ATTEMPT_REF)
        expired = AttemptExpired(_ATTEMPT_KEY, _ATTEMPT_REF)
        for value in (complete, failed, cancelled, expired):
            self.assertTrue(is_authoritative_terminal_outcome(value))

        class CompleteSubclass(AttemptCompleteReceipt):
            pass

        class Lookalike:
            pass

        self.assertFalse(
            is_authoritative_terminal_outcome(
                CompleteSubclass(
                    execution_attempt_ref=_ATTEMPT_REF,
                    analysis_result_ref="analysis_result:sha256:" + "4" * 64,
                    committed_at=datetime(2026, 1, 1, tzinfo=UTC),
                    replayed=False,
                )
            )
        )
        self.assertFalse(is_authoritative_terminal_outcome(Lookalike()))

    def test_terminal_reconciliation_membership_is_exact_and_union_derived(self) -> None:
        complete = CompleteReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256=_COMMAND_SHA256,
        )
        failed = FailReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
            terminal_command_sha256=_COMMAND_SHA256,
        )
        for value in (complete, failed):
            self.assertTrue(is_terminal_reconciliation_evidence(value))

        class CompleteSubclass(CompleteReconciliationNeeded):
            pass

        class Lookalike:
            pass

        self.assertFalse(
            is_terminal_reconciliation_evidence(
                CompleteSubclass(
                    reason=complete.reason,
                    provider_attempt_key=complete.provider_attempt_key,
                    execution_attempt_ref=complete.execution_attempt_ref,
                    terminal_command_sha256=complete.terminal_command_sha256,
                )
            )
        )
        self.assertFalse(is_terminal_reconciliation_evidence(Lookalike()))
        self.assertEqual(
            frozenset(_TERMINAL_RECONCILIATION_EVIDENCE_TYPES),
            _union_members(TerminalReconciliationEvidence),
        )
        self.assertEqual(
            len(_TERMINAL_RECONCILIATION_EVIDENCE_TYPES),
            len(set(_TERMINAL_RECONCILIATION_EVIDENCE_TYPES)),
        )
        self.assertTrue(
            _union_members(AuthoritativeTerminalOutcome).isdisjoint(
                _union_members(TerminalReconciliationEvidence)
            )
        )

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

    def test_reconciliation_rejects_drift_with_closed_reasons(self) -> None:
        for result_type in (CompleteReconciliationNeeded, FailReconciliationNeeded):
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
                    "terminal_reconciliation_reason",
                )

                with self.assertRaises(RunOutcomeError) as caught:
                    result_type(
                        reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND,
                        provider_attempt_key=_ATTEMPT_KEY,
                        execution_attempt_ref=_ATTEMPT_REF,
                        terminal_command_sha256=_COMMAND_SHA256,
                        protocol_failure_reason=(
                            ProviderProtocolFailureReason.AUTHENTICATION_FAILED
                        ),
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "terminal_protocol_failure_reason",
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
                lambda: InvalidCompleteResponseEvidence(
                    reason="invalid_json",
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

    def test_fatal_error_retains_only_valid_reconciliation(self) -> None:
        evidence = AttemptStateContradiction(
            provider_attempt_key=_ATTEMPT_KEY,
            execution_attempt_ref=_ATTEMPT_REF,
        )
        error = FatalRunError("attempt_observation_failed", reconciliation=evidence)
        self.assertEqual(error.reason, "attempt_observation_failed")
        self.assertIs(error.reconciliation, evidence)
        self.assertEqual(str(error), "run one stopped: attempt_observation_failed")

        for construct, reason in (
            (lambda: FatalRunError("Invalid reason"), "fatal_reason"),
            (
                lambda: FatalRunError(
                    "attempt_observation_failed",
                    reconciliation=object(),
                ),
                "fatal_reconciliation_type",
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
