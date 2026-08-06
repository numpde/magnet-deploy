"""Prove exact terminal retention, delivery, reconciliation, and retirement."""

from __future__ import annotations

from base64 import b64encode
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace
import unittest

from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    prepare_attempt_complete,
    prepare_attempt_fail,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptReadUnavailable,
    ExecutionAttemptUnavailable,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)
from magnet_provider.run_outcome import (
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    FatalRunError,
    FailReconciliationNeeded,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    JobCancelled,
    StartReconciliationNeeded,
    TerminalReconciliationReason,
)
from magnet_provider.terminal_delivery import (
    deliver_retained_terminal_intent,
    retain_and_deliver_terminal_command,
    terminal_intent_matches_replayable_reconciliation,
)
from magnet_provider.terminal_intent import (
    TerminalCommand,
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentUnavailable,
    terminal_command_sha256,
)


PROVIDER_REF = "provider:one"
PROVIDER_ATTEMPT_KEY = "magnet-provider.v1:" + "a" * 64
JOB_REF = "job:one"
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
RESULT_SCHEMA_ID = "test.provider.analysis_result.v1"
CANONICAL_RESULT = canonical_json_bytes({"result": "exact"})
RESULT_FINGERPRINT = "sha256:" + sha256(CANONICAL_RESULT).hexdigest()
ANALYSIS_RESULT_REF = "analysis_result:sha256:" + sha256(
    canonical_json_bytes(
        {
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "result_fingerprint": RESULT_FINGERPRINT,
            "result_schema_id": RESULT_SCHEMA_ID,
        }
    )
).hexdigest()
FAILURE_CODE = "model_output_invalid"
FAILURE_MESSAGE = "Model output did not satisfy the release contract."


def _complete_command() -> PreparedAttemptComplete:
    return prepare_attempt_complete(
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        result_schema_id=RESULT_SCHEMA_ID,
        canonical_result=CANONICAL_RESULT,
    )


def _fail_command() -> PreparedAttemptFail:
    return prepare_attempt_fail(
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        failure_code=FAILURE_CODE,
        failure_message=FAILURE_MESSAGE,
    )


def _complete_response(**changes: object) -> bytes:
    values = {
        "analysis_result_ref": ANALYSIS_RESULT_REF,
        "committed_at": "2026-07-13T12:35:00Z",
        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
        "replayed": False,
        "result_byte_length": len(CANONICAL_RESULT),
        "result_fingerprint": RESULT_FINGERPRINT,
        "result_schema_id": RESULT_SCHEMA_ID,
        "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    }
    return canonical_json_bytes(values | changes)


def _fail_response(**changes: object) -> bytes:
    values = {
        "committed_at": "2026-07-13T12:35:00Z",
        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
        "failure_code": FAILURE_CODE,
        "failure_message": FAILURE_MESSAGE,
        "replayed": False,
        "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    }
    return canonical_json_bytes(values | changes)


def _attempt_response(*, job_state: str) -> bytes:
    return canonical_json_bytes(
        {
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "job_ref": JOB_REF,
            "job_state": job_state,
            "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
            "state": "in_progress",
        }
    )


class _MemoryStore:
    def __init__(self, calls: list[str]) -> None:
        self.calls = calls
        self.intent: TerminalIntent | None = None
        self.retained: list[TerminalIntent] = []
        self.cleared: list[TerminalIntent] = []
        self.retain_failures: list[TerminalIntentError] = []
        self.clear_failures: list[TerminalIntentError] = []

    def retain(
        self,
        *,
        provider_attempt_key: str,
        job_ref: str,
        command: TerminalCommand,
    ) -> TerminalIntent:
        self.calls.append("retain")
        if self.retain_failures:
            raise self.retain_failures.pop(0)
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=provider_attempt_key,
            job_ref=job_ref,
            command=command,
        )
        if self.intent is not None and self.intent != intent:
            raise TerminalIntentError(operation="retain", reason="slot_occupied")
        self.intent = intent
        self.retained.append(intent)
        return intent

    def clear(self, intent: TerminalIntent, /) -> None:
        self.calls.append("clear")
        if self.clear_failures:
            raise self.clear_failures.pop(0)
        if self.intent != intent:
            raise TerminalIntentError(operation="clear", reason="intent_mismatch")
        self.cleared.append(intent)
        self.intent = None


class _Protocol:
    def __init__(
        self,
        calls: list[str],
        *,
        complete: tuple[object, ...] = (),
        fail: tuple[object, ...] = (),
        reads: tuple[object, ...] = (),
    ) -> None:
        self.calls = calls
        self.complete_outcomes = list(complete)
        self.fail_outcomes = list(fail)
        self.read_outcomes = list(reads)
        self.complete_commands: list[PreparedAttemptComplete] = []
        self.fail_commands: list[PreparedAttemptFail] = []
        self.attempt_reads: list[str] = []

    async def complete_attempt(self, command: PreparedAttemptComplete, /) -> object:
        self.calls.append("complete")
        self.complete_commands.append(command)
        outcome = self.complete_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def fail_attempt(self, command: PreparedAttemptFail, /) -> object:
        self.calls.append("fail")
        self.fail_commands.append(command)
        outcome = self.fail_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def read_execution_attempt(self, execution_attempt_ref: str, /) -> object:
        self.calls.append("read")
        self.attempt_reads.append(execution_attempt_ref)
        outcome = self.read_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _unexpected_store_retry(_error: TerminalIntentUnavailable) -> bool:
    raise AssertionError("store retry was not expected")


async def _unexpected_redelivery() -> bool:
    raise AssertionError("redelivery was not expected")


class TerminalDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_replayability_predicate_accepts_complete_and_fail_uncertainty(self) -> None:
        for command in (_complete_command(), _fail_command()):
            intent = TerminalIntent(
                server_a_origin="https://server-a.test",
                provider_ref=PROVIDER_REF,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=command,
            )
            for reason in (
                TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            ):
                evidence_type = (
                    CompleteReconciliationNeeded
                    if type(command) is PreparedAttemptComplete
                    else FailReconciliationNeeded
                )
                evidence = evidence_type(
                    reason=reason,
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    execution_attempt_ref=command.execution_attempt_ref,
                    terminal_command_sha256=terminal_command_sha256(command),
                )
                with self.subTest(command=type(command).__name__, reason=reason):
                    self.assertTrue(
                        terminal_intent_matches_replayable_reconciliation(
                            intent, evidence, job_ref=JOB_REF
                        )
                    )

    def test_replayability_predicate_rejects_nonreplayable_evidence(self) -> None:
        command = _complete_command()
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
        )
        base = CompleteReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256=terminal_command_sha256(command),
        )
        invalid_cases: tuple[object, ...] = (
            None,
            StartReconciliationNeeded(PROVIDER_ATTEMPT_KEY),
            AnalysisReconciliationNeeded(
                reason=AnalysisReconciliationReason.INDETERMINATE,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
            InvalidCompleteResponseEvidence(
                reason="invalid_response_json",
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                terminal_command_sha256=terminal_command_sha256(command),
            ),
            DriftingCompleteResponseEvidence(
                reason="result_fingerprint_mismatch",
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                terminal_command_sha256=terminal_command_sha256(command),
            ),
            InvalidFailResponseEvidence(
                reason="invalid_response_json",
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                terminal_command_sha256=terminal_command_sha256(command),
            ),
            DriftingFailResponseEvidence(
                reason="result_fingerprint_mismatch",
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                terminal_command_sha256=terminal_command_sha256(command),
            ),
            replace(
                base,
                reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND,
            ),
            replace(
                base,
                reason=TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
            ),
            replace(
                base,
                protocol_failure_reason=ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
            ),
            FailReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                terminal_command_sha256=terminal_command_sha256(_fail_command()),
                protocol_failure_reason=ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
            ),
        )
        for evidence in invalid_cases:
            with self.subTest(evidence=type(evidence).__name__):
                self.assertFalse(
                    terminal_intent_matches_replayable_reconciliation(
                        intent, evidence, job_ref=JOB_REF  # type: ignore[arg-type]
                    )
                )

    def test_replayability_predicate_rejects_binding_and_type_mismatches(self) -> None:
        command = _complete_command()
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
        )
        evidence = CompleteReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256=terminal_command_sha256(command),
        )
        mismatches = (
            (replace(intent, job_ref="job:alternate"), evidence, JOB_REF),
            (intent, evidence, "job:alternate"),
            (
                intent,
                replace(
                    evidence,
                    provider_attempt_key="magnet-provider.v1:" + "b" * 64,
                ),
                JOB_REF,
            ),
            (
                intent,
                replace(
                    evidence,
                    execution_attempt_ref="execution_attempt:sha256:" + "3" * 64,
                ),
                JOB_REF,
            ),
            (
                intent,
                replace(evidence, terminal_command_sha256="sha256:" + "f" * 64),
                JOB_REF,
            ),
            (
                replace(intent, command=_fail_command()),
                evidence,
                JOB_REF,
            ),
        )
        for candidate_intent, candidate_evidence, candidate_job_ref in mismatches:
            with self.subTest(mismatch=candidate_evidence):
                self.assertFalse(
                    terminal_intent_matches_replayable_reconciliation(
                        candidate_intent,
                        candidate_evidence,
                        job_ref=candidate_job_ref,
                    )
                )

    def test_replayability_predicate_rejects_closed_type_drift_and_is_pure(self) -> None:
        command = _complete_command()
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
        )
        evidence = CompleteReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            terminal_command_sha256=terminal_command_sha256(command),
        )

        class IntentSubclass(TerminalIntent):
            pass

        class EvidenceSubclass(CompleteReconciliationNeeded):
            pass

        class EvidenceLookalike:
            def __init__(self) -> None:
                self.reason = evidence.reason
                self.provider_attempt_key = evidence.provider_attempt_key
                self.execution_attempt_ref = evidence.execution_attempt_ref
                self.terminal_command_sha256 = evidence.terminal_command_sha256
                self.protocol_failure_reason = evidence.protocol_failure_reason

        class Lookalike:
            def __init__(self) -> None:
                self.job_ref = JOB_REF
                self.command = command

        intent_subclass = IntentSubclass(
            "https://server-a.test",
            PROVIDER_REF,
            PROVIDER_ATTEMPT_KEY,
            JOB_REF,
            command,
        )
        evidence_subclass = EvidenceSubclass(
            reason=evidence.reason,
            provider_attempt_key=evidence.provider_attempt_key,
            execution_attempt_ref=evidence.execution_attempt_ref,
            terminal_command_sha256=evidence.terminal_command_sha256,
        )

        before_intent = intent
        before_evidence = evidence
        for candidate_intent, candidate_evidence, candidate_job in (
            (None, evidence, JOB_REF),
            (Lookalike(), evidence, JOB_REF),
            (intent_subclass, evidence, JOB_REF),
            (intent, evidence_subclass, JOB_REF),
            (intent, EvidenceLookalike(), JOB_REF),
            (intent, evidence, 1),
        ):
            with self.subTest(candidate=type(candidate_intent).__name__):
                self.assertFalse(
                    terminal_intent_matches_replayable_reconciliation(
                        candidate_intent,
                        candidate_evidence,
                        job_ref=candidate_job,  # type: ignore[arg-type]
                    )
                )
        self.assertIs(intent, before_intent)
        self.assertIs(evidence, before_evidence)

    async def test_campaign_inputs_are_validated_before_effects(self) -> None:
        calls: list[str] = []
        store = _MemoryStore(calls)
        client = _Protocol(calls)

        with self.assertRaises(FatalRunError) as raised:
            await retain_and_deliver_terminal_command(
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=object(),  # type: ignore[arg-type]
                provider_client=client,
                wait_before_retention_retry=_unexpected_store_retry,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )

        self.assertEqual(raised.exception.reason, "terminal_intent_command_type")
        self.assertEqual(calls, [])

        with self.assertRaises(FatalRunError) as raised:
            await deliver_retained_terminal_intent(
                TerminalIntent(
                    server_a_origin="https://server-a.test",
                    provider_ref=PROVIDER_REF,
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    job_ref=JOB_REF,
                    command=_complete_command(),
                ),
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_client=client,
                prior_delivery_commit_possible=1,  # type: ignore[arg-type]
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )

        self.assertEqual(
            raised.exception.reason,
            "terminal_delivery_prior_commit_possible_type",
        )
        self.assertEqual(calls, [])

    async def test_retained_delivery_accepts_clear_only_store(self) -> None:
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=_complete_command(),
        )
        calls: list[object] = []

        class ClearOnly:
            def clear(self, candidate: TerminalIntent, /) -> None:
                calls.append(candidate)

        store = ClearOnly()
        protocol_calls: list[str] = []
        client = _Protocol(protocol_calls, complete=(_complete_response(),))
        result = await deliver_retained_terminal_intent(
            intent,
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_client=client,
            prior_delivery_commit_possible=False,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=_unexpected_store_retry,
        )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(calls, [intent])
        self.assertEqual(protocol_calls, ["complete"])
        for foreign_port in ("retain", "load", "acquire_runtime_ownership", "close"):
            self.assertFalse(hasattr(store, foreign_port))

    async def test_retained_delivery_rejects_invalid_clear_before_provider_effects(self) -> None:
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=_complete_command(),
        )
        for store in (object(), SimpleNamespace(clear=object())):
            with self.subTest(store=store):
                calls: list[str] = []
                client = _Protocol(calls, complete=(_complete_response(),))
                with self.assertRaises(TypeError):
                    await deliver_retained_terminal_intent(
                        intent,
                        event_logging=ProviderEventLogging.load(),
                        terminal_intents=store,  # type: ignore[arg-type]
                        provider_client=client,
                        prior_delivery_commit_possible=False,
                        wait_before_redelivery=_unexpected_redelivery,
                        wait_before_retirement_retry=_unexpected_store_retry,
                    )
                self.assertEqual(calls, [])

    async def test_foreign_retirement_result_fails_closed_without_retry(self) -> None:
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=_complete_command(),
        )
        foreign = object()
        retired: list[TerminalIntent] = []
        retry_calls = 0

        class ForeignRetirement:
            def clear(self, candidate: TerminalIntent, /) -> object:
                retired.append(candidate)
                return foreign

        async def retirement_retry(_error: TerminalIntentUnavailable) -> bool:
            nonlocal retry_calls
            retry_calls += 1
            return True

        protocol_calls: list[str] = []
        client = _Protocol(protocol_calls, complete=(_complete_response(),))
        with self.assertRaises(FatalRunError) as raised:
            await deliver_retained_terminal_intent(
                intent,
                event_logging=ProviderEventLogging.load(),
                terminal_intents=ForeignRetirement(),
                provider_client=client,
                prior_delivery_commit_possible=False,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=retirement_retry,
            )

        self.assertEqual(raised.exception.reason, "terminal_intent_retirement_result")
        self.assertIsNone(raised.exception.reconciliation)
        self.assertEqual(retired, [intent])
        self.assertEqual(retry_calls, 0)
        self.assertEqual(protocol_calls, ["complete"])
        self.assertNotIn(repr(foreign), str(raised.exception))
        self.assertNotIn(repr(foreign), repr(raised.exception))

    async def test_malformed_retention_result_is_not_delivered(self) -> None:
        calls: list[str] = []

        class MalformedStore(_MemoryStore):
            def retain(self, **_kwargs: object) -> object:
                self.calls.append("retain")
                return object()

        store = MalformedStore(calls)
        client = _Protocol(calls)
        with self.assertRaises(FatalRunError) as raised:
            await retain_and_deliver_terminal_command(
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=_complete_command(),
                provider_client=client,
                wait_before_retention_retry=_unexpected_store_retry,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )

        self.assertEqual(raised.exception.reason, "terminal_intent_retention_result")
        self.assertIs(type(raised.exception.reconciliation), CompleteReconciliationNeeded)
        self.assertEqual(calls, ["retain"])

    async def test_retry_decisions_require_exact_booleans(self) -> None:
        calls: list[str] = []
        store = _MemoryStore(calls)
        store.retain_failures.append(
            TerminalIntentUnavailable(operation="retain", reason="busy")
        )

        async def invalid_retention(_error: TerminalIntentUnavailable) -> object:
            return 1

        with self.assertRaises(FatalRunError) as raised:
            await retain_and_deliver_terminal_command(
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=_complete_command(),
                provider_client=_Protocol(calls),
                wait_before_retention_retry=invalid_retention,  # type: ignore[arg-type]
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )
        self.assertEqual(
            raised.exception.reason,
            "terminal_intent_retention_retry_result",
        )
        self.assertIs(type(raised.exception.reconciliation), CompleteReconciliationNeeded)

        store = _MemoryStore(calls)
        client = _Protocol(
            calls,
            complete=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
            ),
        )

        async def invalid_redelivery() -> object:
            return "yes"

        with self.assertRaises(FatalRunError) as raised:
            await retain_and_deliver_terminal_command(
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=_complete_command(),
                provider_client=client,
                wait_before_retention_retry=_unexpected_store_retry,
                wait_before_redelivery=invalid_redelivery,  # type: ignore[arg-type]
                wait_before_retirement_retry=_unexpected_store_retry,
            )
        self.assertEqual(raised.exception.reason, "terminal_redelivery_retry_result")
        self.assertIs(type(raised.exception.reconciliation), CompleteReconciliationNeeded)
        self.assertIs(
            raised.exception.reconciliation.reason,
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        )

        store = _MemoryStore(calls)
        store.clear_failures.append(
            TerminalIntentUnavailable(operation="clear", reason="busy")
        )
        intent = store.retain(
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=_fail_command(),
        )
        client = _Protocol(calls, fail=(_fail_response(),))

        async def invalid_retirement(_error: TerminalIntentUnavailable) -> object:
            return None

        with self.assertRaises(FatalRunError) as raised:
            await deliver_retained_terminal_intent(
                intent,
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_client=client,
                prior_delivery_commit_possible=False,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=invalid_retirement,  # type: ignore[arg-type]
            )
        self.assertEqual(
            raised.exception.reason,
            "terminal_intent_retirement_retry_result",
        )
        self.assertIsNone(raised.exception.reconciliation)
        self.assertIs(store.intent, intent)

    async def test_complete_retains_delivers_and_retires_exact_command(self) -> None:
        calls: list[str] = []
        command = _complete_command()
        store = _MemoryStore(calls)
        client = _Protocol(calls, complete=(_complete_response(),))

        result = await retain_and_deliver_terminal_command(
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
            provider_client=client,
            wait_before_retention_retry=_unexpected_store_retry,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=_unexpected_store_retry,
        )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(calls, ["retain", "complete", "clear"])
        self.assertIs(client.complete_commands[0], command)
        self.assertEqual(store.cleared, store.retained)
        self.assertIsNone(store.intent)

    async def test_fail_retains_delivers_and_retires_exact_command(self) -> None:
        calls: list[str] = []
        command = _fail_command()
        store = _MemoryStore(calls)
        client = _Protocol(calls, fail=(_fail_response(),))

        result = await retain_and_deliver_terminal_command(
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
            provider_client=client,
            wait_before_retention_retry=_unexpected_store_retry,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=_unexpected_store_retry,
        )

        self.assertIs(type(result), AttemptFailReceipt)
        self.assertEqual(calls, ["retain", "fail", "clear"])
        self.assertIs(client.fail_commands[0], command)
        self.assertIsNone(store.intent)

    async def test_unavailable_redelivery_reuses_exact_command(self) -> None:
        for certainty in ExecutionAttemptCommitCertainty:
            with self.subTest(certainty=certainty.value):
                calls: list[str] = []
                command = _complete_command()
                store = _MemoryStore(calls)
                client = _Protocol(
                    calls,
                    complete=(
                        ExecutionAttemptUnavailable(certainty),
                        _complete_response(replayed=True),
                    ),
                )
                waits = 0

                async def redeliver() -> bool:
                    nonlocal waits
                    waits += 1
                    return True

                result = await retain_and_deliver_terminal_command(
                    event_logging=ProviderEventLogging.load(),
                    terminal_intents=store,
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    job_ref=JOB_REF,
                    command=command,
                    provider_client=client,
                    wait_before_retention_retry=_unexpected_store_retry,
                    wait_before_redelivery=redeliver,
                    wait_before_retirement_retry=_unexpected_store_retry,
                )

                self.assertIs(type(result), AttemptCompleteReceipt)
                self.assertTrue(result.replayed)
                self.assertEqual(waits, 1)
                self.assertEqual(client.complete_commands, [command, command])

    async def test_prior_commit_ambiguity_is_not_downgraded(self) -> None:
        calls: list[str] = []
        command = _fail_command()
        store = _MemoryStore(calls)
        intent = store.retain(
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
        )
        client = _Protocol(
            calls,
            fail=(
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
            ),
        )

        with self.assertRaises(FatalRunError) as raised:
            await deliver_retained_terminal_intent(
                intent,
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_client=client,
                prior_delivery_commit_possible=True,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )

        evidence = raised.exception.reconciliation
        self.assertIs(type(evidence), FailReconciliationNeeded)
        self.assertIs(
            evidence.reason,
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        )
        self.assertIs(
            evidence.protocol_failure_reason,
            ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
        )
        self.assertIs(store.intent, intent)

    async def test_complete_conflict_cancellation_retires_intent(self) -> None:
        calls: list[str] = []
        command = _complete_command()
        store = _MemoryStore(calls)
        client = _Protocol(
            calls,
            complete=(ExecutionAttemptConflict(),),
            reads=(_attempt_response(job_state="cancelled"),),
        )

        result = await retain_and_deliver_terminal_command(
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
            provider_client=client,
            wait_before_retention_retry=_unexpected_store_retry,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=_unexpected_store_retry,
        )

        self.assertEqual(
            result,
            JobCancelled(PROVIDER_ATTEMPT_KEY, EXECUTION_ATTEMPT_REF),
        )
        self.assertEqual(calls, ["retain", "complete", "read", "clear"])
        self.assertEqual(client.attempt_reads, [EXECUTION_ATTEMPT_REF])
        self.assertIsNone(store.intent)

    async def test_failed_conflict_does_not_resolve_cancellation(self) -> None:
        calls: list[str] = []
        command = _fail_command()
        store = _MemoryStore(calls)
        client = _Protocol(
            calls,
            fail=(ExecutionAttemptConflict(),),
            reads=(_attempt_response(job_state="cancelled"),),
        )

        result = await retain_and_deliver_terminal_command(
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=command,
            provider_client=client,
            wait_before_retention_retry=_unexpected_store_retry,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=_unexpected_store_retry,
        )

        self.assertIs(type(result), FailReconciliationNeeded)
        self.assertIs(
            result.reason,
            TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
        )
        self.assertEqual(client.attempt_reads, [])
        self.assertIsNotNone(store.intent)
        self.assertEqual(store.cleared, [])

    async def test_unavailable_conflict_observation_preserves_conflict(self) -> None:
        for read_outcome in (
            ExecutionAttemptReadUnavailable(),
            _attempt_response(job_state="submitted"),
            ExecutionAttemptNotFound(),
        ):
            with self.subTest(read=type(read_outcome).__name__):
                calls: list[str] = []
                store = _MemoryStore(calls)
                client = _Protocol(
                    calls,
                    complete=(ExecutionAttemptConflict(),),
                    reads=(read_outcome,),
                )

                result = await retain_and_deliver_terminal_command(
                    event_logging=ProviderEventLogging.load(),
                    terminal_intents=store,
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                    job_ref=JOB_REF,
                    command=_complete_command(),
                    provider_client=client,
                    wait_before_retention_retry=_unexpected_store_retry,
                    wait_before_redelivery=_unexpected_redelivery,
                    wait_before_retirement_retry=_unexpected_store_retry,
                )

                self.assertIs(type(result), CompleteReconciliationNeeded)
                self.assertIs(
                    result.reason,
                    TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
                )
                self.assertIsNotNone(store.intent)

    async def test_adapter_exception_is_commit_possible_and_retained(self) -> None:
        calls: list[str] = []
        store = _MemoryStore(calls)
        client = _Protocol(
            calls,
            complete=(RuntimeError("private transport diagnostic"),),
        )

        with self.assertRaises(FatalRunError) as raised:
            await retain_and_deliver_terminal_command(
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=_complete_command(),
                provider_client=client,
                wait_before_retention_retry=_unexpected_store_retry,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )

        evidence = raised.exception.reconciliation
        self.assertEqual(
            raised.exception.reason,
            "provider_complete_delivery_exception",
        )
        self.assertIs(type(evidence), CompleteReconciliationNeeded)
        self.assertIs(
            evidence.reason,
            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        )
        self.assertNotIn("private", str(raised.exception))
        self.assertIsNotNone(store.intent)

    async def test_retention_and_retirement_retries_remain_distinct(self) -> None:
        calls: list[str] = []
        store = _MemoryStore(calls)
        store.retain_failures.append(
            TerminalIntentUnavailable(operation="retain", reason="busy")
        )
        store.clear_failures.append(
            TerminalIntentUnavailable(operation="clear", reason="busy")
        )
        client = _Protocol(calls, fail=(_fail_response(),))
        retention: list[str] = []
        retirement: list[str] = []

        async def retry_retention(error: TerminalIntentUnavailable) -> bool:
            retention.append(error.operation)
            return True

        async def retry_retirement(error: TerminalIntentUnavailable) -> bool:
            retirement.append(error.operation)
            return True

        result = await retain_and_deliver_terminal_command(
            event_logging=ProviderEventLogging.load(),
            terminal_intents=store,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            job_ref=JOB_REF,
            command=_fail_command(),
            provider_client=client,
            wait_before_retention_retry=retry_retention,
            wait_before_redelivery=_unexpected_redelivery,
            wait_before_retirement_retry=retry_retirement,
        )

        self.assertIs(type(result), AttemptFailReceipt)
        self.assertEqual(retention, ["retain"])
        self.assertEqual(retirement, ["clear"])
        self.assertEqual(calls, ["retain", "retain", "fail", "clear", "clear"])

    async def test_declined_retention_has_proven_not_committed_evidence(self) -> None:
        calls: list[str] = []
        store = _MemoryStore(calls)
        store.retain_failures.append(
            TerminalIntentUnavailable(operation="retain", reason="busy")
        )

        async def decline(_error: TerminalIntentUnavailable) -> bool:
            return False

        with self.assertRaises(FatalRunError) as raised:
            await retain_and_deliver_terminal_command(
                event_logging=ProviderEventLogging.load(),
                terminal_intents=store,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                job_ref=JOB_REF,
                command=_complete_command(),
                provider_client=_Protocol(calls),
                wait_before_retention_retry=decline,
                wait_before_redelivery=_unexpected_redelivery,
                wait_before_retirement_retry=_unexpected_store_retry,
            )

        evidence = raised.exception.reconciliation
        self.assertIs(type(evidence), CompleteReconciliationNeeded)
        self.assertIs(
            evidence.reason,
            TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
        )
        self.assertIsNone(store.intent)

    async def test_invalid_and_drifting_receipts_leave_intent_retained(self) -> None:
        cases = (
            (
                _complete_command(),
                b"private malformed response",
                "invalid_complete_response:invalid_response_json",
            ),
            (
                _fail_command(),
                _fail_response(failure_message="different"),
                "drifting_fail_response:failure_message_mismatch",
            ),
        )
        for command, response, reason in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                store = _MemoryStore(calls)
                client = _Protocol(
                    calls,
                    complete=(
                        (response,)
                        if type(command) is PreparedAttemptComplete
                        else ()
                    ),
                    fail=(response,) if type(command) is PreparedAttemptFail else (),
                )

                with self.assertRaises(FatalRunError) as raised:
                    await retain_and_deliver_terminal_command(
                        event_logging=ProviderEventLogging.load(),
                        terminal_intents=store,
                        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                        job_ref=JOB_REF,
                        command=command,
                        provider_client=client,
                        wait_before_retention_retry=_unexpected_store_retry,
                        wait_before_redelivery=_unexpected_redelivery,
                        wait_before_retirement_retry=_unexpected_store_retry,
                    )

                self.assertEqual(raised.exception.reason, reason)
                self.assertIsNotNone(store.intent)
                self.assertEqual(store.cleared, [])


if __name__ == "__main__":
    unittest.main()
