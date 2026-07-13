from __future__ import annotations

from base64 import b64encode
from dataclasses import fields
from datetime import UTC, datetime
from hashlib import sha256
import unittest

from magnet_provider.attempt_identity import provider_attempt_key
from magnet_provider.attempt_outcome import (
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    AttemptFailReceipt,
    PreparedAttemptFail,
)
from magnet_provider.attempt_start import (
    ATTEMPT_START_REQUEST_SCHEMA_ID,
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    PreparedAttemptStart,
    StartDisposition,
    ValidatedStartResponse,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.controller import (
    AnalysisFailed,
    AnalysisProcessorIdentity,
    AnalysisReconciliationNeeded,
    AnalysisRequest,
    ControllerValueError,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    FailureSubmitted,
    FatalRunError,
    ExistingInProgress,
    ExistingTerminal,
    InvalidStartResponseEvidence,
    InvalidFailResponseEvidence,
    RunAuthority,
    SelectedJob,
    run_one,
)
from magnet_provider.job_input import (
    JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
    JOB_INPUT_SCHEMA_ID,
    AdmittedFeedInputFacts,
    VerifiedCanonicalJobInput,
)
from magnet_provider.run_generation import (
    CreatedAtWindow,
    RunGenerationIdentity,
    run_generation_fingerprint,
)


JOB_REF = "job:one"
PROVIDER_REF = "provider:one"
ANALYSIS_KIND_REF = "mol_from_1h_peaks"
RELEASE_FINGERPRINT = "sha256:" + "1" * 64
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
FAILURE_CODE = "model_output_invalid"
FAILURE_MESSAGE = "Model output did not satisfy the release contract."
CREATED_AT = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)
CANONICAL_INPUT = canonical_json_bytes(
    {
        "freeform_text": "private scientific input",
        "schema_id": JOB_INPUT_SCHEMA_ID,
    }
)
INPUT_FINGERPRINT = "sha256:" + sha256(CANONICAL_INPUT).hexdigest()


def _input_response() -> bytes:
    return canonical_json_bytes(
        {
            "canonical_input_base64": b64encode(CANONICAL_INPUT).decode("ascii"),
            "input_byte_length": len(CANONICAL_INPUT),
            "input_fingerprint": INPUT_FINGERPRINT,
            "input_schema_id": JOB_INPUT_SCHEMA_ID,
            "job_ref": JOB_REF,
            "schema_id": JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
        }
    )


def _start_response(
    *,
    state: str = "in_progress",
    replayed: bool = False,
    job_ref: str = JOB_REF,
) -> bytes:
    return canonical_json_bytes(
        {
            "analysis_kind_ref": ANALYSIS_KIND_REF,
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "job_ref": job_ref,
            "provider_ref": PROVIDER_REF,
            "replayed": replayed,
            "schema_id": ATTEMPT_START_RESPONSE_SCHEMA_ID,
            "started_at": "2026-07-13T12:34:56.123456Z",
            "state": state,
        }
    )


def _fail_response(**changes: object) -> bytes:
    values = {
        "committed_at": "2026-07-13T12:35:00Z",
        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
        "failure_code": FAILURE_CODE,
        "failure_message": FAILURE_MESSAGE,
        "replayed": False,
        "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    }
    return canonical_json_bytes(values | changes)  # type: ignore[arg-type]


def _generation() -> RunGenerationIdentity:
    return RunGenerationIdentity(
        provider_ref=PROVIDER_REF,
        analysis_kind_ref=ANALYSIS_KIND_REF,
        provider_release_fingerprint=RELEASE_FINGERPRINT,
        generation_id="manual-20260713",
        scope=CreatedAtWindow(
            not_before=datetime(2026, 7, 13, tzinfo=UTC),
            not_after=datetime(2026, 7, 14, tzinfo=UTC),
        ),
    )


def _authority() -> RunAuthority:
    generation = _generation()
    return RunAuthority(
        generation=generation,
        generation_fingerprint=run_generation_fingerprint(generation),
        allowed_failures=frozenset({AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE)}),
    )


def _selection() -> SelectedJob:
    return SelectedJob(
        input_facts=AdmittedFeedInputFacts(
            job_ref=JOB_REF,
            input_schema_id=JOB_INPUT_SCHEMA_ID,
            input_fingerprint=INPUT_FINGERPRINT,
            input_byte_length=len(CANONICAL_INPUT),
        ),
        analysis_kind_ref=ANALYSIS_KIND_REF,
        created_at=CREATED_AT,
    )


class _StrictProtocolClient:
    def __init__(
        self,
        calls: list[str],
        *,
        start_response: bytes | None = None,
        fail_response: bytes | None = None,
    ) -> None:
        self._calls = calls
        self._start_response = start_response or _start_response()
        self._fail_response = fail_response or _fail_response()
        self.start_command: PreparedAttemptStart | None = None
        self.fail_command: PreparedAttemptFail | None = None

    async def read_job_input(
        self,
        *,
        job_ref: str,
        analysis_kind_ref: str,
    ) -> bytes:
        if (
            self._calls
            or job_ref != JOB_REF
            or analysis_kind_ref != ANALYSIS_KIND_REF
        ):
            raise AssertionError("unexpected input read")
        self._calls.append("input.read")
        return _input_response()

    async def start_attempt(self, command: PreparedAttemptStart, /) -> bytes:
        if self._calls != ["input.read"] or type(command) is not PreparedAttemptStart:
            raise AssertionError("unexpected attempt start")
        self._calls.append("attempt.start")
        self.start_command = command
        return self._start_response

    async def fail_attempt(self, command: PreparedAttemptFail, /) -> bytes:
        if self._calls != ["input.read", "attempt.start", "analysis.process"] or (
            type(command) is not PreparedAttemptFail
        ):
            raise AssertionError("unexpected attempt fail")
        self._calls.append("attempt.fail")
        self.fail_command = command
        return self._fail_response

    async def complete_attempt(self, *_args: object, **_kwargs: object) -> bytes:
        raise AssertionError("complete must not be called in the failure path")


class _StrictFailureProcessor:
    def __init__(self, calls: list[str], outcome: AnalysisFailed) -> None:
        self._calls = calls
        self._outcome = outcome
        self.requests: list[AnalysisRequest] = []
        self.identity = AnalysisProcessorIdentity(
            analysis_kind_ref=ANALYSIS_KIND_REF,
            provider_release_fingerprint=RELEASE_FINGERPRINT,
        )

    async def process(self, request: AnalysisRequest, /) -> AnalysisFailed:
        if self._calls != ["input.read", "attempt.start"] or (
            type(request) is not AnalysisRequest
        ):
            raise AssertionError("unexpected analysis call")
        self._calls.append("analysis.process")
        self.requests.append(request)
        return self._outcome


class RunOneFailurePathTests(unittest.IsolatedAsyncioTestCase):
    def test_fail_evidence_is_copied_and_revalidated_by_fatal_error(self) -> None:
        evidence = DriftingFailResponseEvidence(
            "failure_message_mismatch",
            "magnet-e01.v1:" + "3" * 64,
            EXECUTION_ATTEMPT_REF,
            "sha256:" + "4" * 64,
        )
        fatal = FatalRunError("drifting_fail_response:failure_message_mismatch", reconciliation=evidence)
        object.__setattr__(evidence, "terminal_command_sha256", "invalid")
        self.assertEqual(
            fatal.reconciliation.terminal_command_sha256,
            "sha256:" + "4" * 64,
        )
        with self.assertRaises(ControllerValueError):
            FatalRunError(
                "drifting_fail_response:failure_message_mismatch",
                reconciliation=evidence,
            )

    def test_start_drift_evidence_owns_a_revalidated_response_copy(self) -> None:
        source = ValidatedStartResponse(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref="job:other",
            analysis_kind_ref=ANALYSIS_KIND_REF,
            provider_ref=PROVIDER_REF,
            state="in_progress",
            started_at=datetime(2026, 7, 13, 12, 34, 56, tzinfo=UTC),
            replayed=False,
        )
        evidence = DriftingStartResponseEvidence(
            "magnet-e01.v1:" + "3" * 64,
            source,
        )
        object.__setattr__(source, "job_ref", "job:mutated_source")
        self.assertEqual(evidence.response.job_ref, "job:other")

        fatal = FatalRunError("drifting_start_response:job_ref_mismatch", reconciliation=evidence)
        object.__setattr__(evidence.response, "job_ref", "job:mutated_evidence")
        self.assertEqual(fatal.reconciliation.response.job_ref, "job:other")

        object.__setattr__(evidence.response, "job_ref", "invalid")
        with self.assertRaises(ControllerValueError):
            FatalRunError("drifting_start_response:job_ref_mismatch", reconciliation=evidence)

    async def test_fresh_attempt_submits_one_exact_allowed_failure(self) -> None:
        authority = _authority()
        allowed_failure = next(iter(authority.allowed_failures))
        generation_fingerprint = authority.generation_fingerprint
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        # The processor and authority are deliberately constructed separately;
        # equality of their pair is policy binding, not shared fake state.
        processor_outcome = AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE)
        self.assertIsNot(processor_outcome, allowed_failure)
        processor = _StrictFailureProcessor(calls, processor_outcome)

        result = await run_one(
            _selection(),
            authority=authority,
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process", "attempt.fail"],
        )
        expected_attempt_key = provider_attempt_key(
            provider_ref=PROVIDER_REF,
            run_generation_fingerprint=generation_fingerprint,
            job_ref=JOB_REF,
            input_fingerprint=INPUT_FINGERPRINT,
        )
        self.assertIsNotNone(client.start_command)
        self.assertEqual(
            client.start_command.canonical_body,  # type: ignore[union-attr]
            canonical_json_bytes(
                {
                    "job_ref": JOB_REF,
                    "provider_attempt_key": expected_attempt_key,
                    "provider_ref": PROVIDER_REF,
                    "schema_id": ATTEMPT_START_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertEqual(len(processor.requests), 1)
        request = processor.requests[0]
        self.assertEqual(
            tuple(field.name for field in fields(AnalysisRequest)),
            ("provider_attempt_key", "job_input"),
        )
        self.assertEqual(request.provider_attempt_key, expected_attempt_key)
        self.assertEqual(request.job_input.canonical_input, CANONICAL_INPUT)
        self.assertIsNotNone(client.fail_command)
        self.assertEqual(
            client.fail_command.canonical_body,  # type: ignore[union-attr]
            canonical_json_bytes(
                {
                    "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                    "failure_code": FAILURE_CODE,
                    "failure_message": FAILURE_MESSAGE,
                    "schema_id": ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertIs(type(result), FailureSubmitted)
        self.assertIs(type(result.receipt), AttemptFailReceipt)
        self.assertEqual(result.receipt.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(
            result.receipt.committed_at,
            datetime(2026, 7, 13, 12, 35, tzinfo=UTC),
        )
        self.assertFalse(result.receipt.replayed)
        self.assertFalse(hasattr(result, "failure_code"))
        self.assertFalse(hasattr(result, "failure_message"))
        self.assertFalse(hasattr(result.receipt, "failure_code"))
        self.assertFalse(hasattr(result.receipt, "failure_message"))

    async def test_unapproved_failure_stops_without_terminal_submission(self) -> None:
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        processor = _StrictFailureProcessor(
            calls,
            AnalysisFailed(
                "model_execution_failed",
                "Model execution failed under the provider release.",
            ),
        )

        with self.assertRaises(FatalRunError) as caught:
            await run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
            )

        self.assertEqual(caught.exception.reason, "analysis_failure_not_allowed")
        self.assertIs(
            type(caught.exception.reconciliation),
            AnalysisReconciliationNeeded,
        )
        self.assertEqual(
            caught.exception.reconciliation.execution_attempt_ref,
            EXECUTION_ATTEMPT_REF,
        )
        self.assertEqual(calls, ["input.read", "attempt.start", "analysis.process"])
        self.assertIsNone(client.fail_command)

    async def test_replayed_start_never_opens_analysis(self) -> None:
        cases = (
            ("in_progress", ExistingInProgress, StartDisposition.REPLAYED_IN_PROGRESS),
            ("succeeded", ExistingTerminal, StartDisposition.REPLAYED_SUCCEEDED),
            ("failed", ExistingTerminal, StartDisposition.REPLAYED_FAILED),
        )
        for state, result_type, disposition in cases:
            with self.subTest(state=state):
                calls: list[str] = []
                client = _StrictProtocolClient(
                    calls,
                    start_response=_start_response(state=state, replayed=True),
                )
                processor = _StrictFailureProcessor(
                    calls,
                    AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                )

                result = await run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=processor,
                )

                self.assertIs(type(result), result_type)
                if type(result) is ExistingInProgress:
                    self.assertEqual(
                        result.provider_attempt_key,
                        client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                    )
                    self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
                else:
                    self.assertIs(type(result), ExistingTerminal)
                    self.assertEqual(result.start_receipt.disposition, disposition)
                    self.assertEqual(
                        result.start_receipt.provider_attempt_key,
                        client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                    )
                    self.assertEqual(
                        result.start_receipt.execution_attempt_ref,
                        EXECUTION_ATTEMPT_REF,
                    )
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.fail_command)

    async def test_processor_release_mismatch_precedes_every_delivery(self) -> None:
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        processor = _StrictFailureProcessor(
            calls,
            AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
        )
        processor.identity = AnalysisProcessorIdentity(
            analysis_kind_ref=ANALYSIS_KIND_REF,
            provider_release_fingerprint="sha256:" + "9" * 64,
        )

        with self.assertRaises(FatalRunError) as caught:
            await run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
            )

        self.assertEqual(caught.exception.reason, "processor_release_mismatch")
        self.assertIsNone(caught.exception.reconciliation)
        self.assertEqual(calls, [])

    async def test_start_response_errors_retain_only_safe_reconciliation(self) -> None:
        cases = (
            (
                b"private malformed response",
                "invalid_start_response:invalid_response_json",
                InvalidStartResponseEvidence,
            ),
            (
                _start_response(job_ref="job:other"),
                "drifting_start_response:job_ref_mismatch",
                DriftingStartResponseEvidence,
            ),
        )
        for start_response, reason, evidence_type in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _StrictProtocolClient(calls, start_response=start_response)
                processor = _StrictFailureProcessor(
                    calls,
                    AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                )

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("start response error did not stop run_one")

                self.assertEqual(caught.reason, reason)
                evidence = caught.reconciliation
                self.assertIs(type(evidence), evidence_type)
                self.assertEqual(
                    evidence.provider_attempt_key,
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                if type(evidence) is InvalidStartResponseEvidence:
                    self.assertFalse(hasattr(evidence, "response"))
                    self.assertEqual(
                        tuple(field.name for field in fields(evidence)),
                        ("provider_attempt_key",),
                    )
                else:
                    self.assertIs(type(evidence), DriftingStartResponseEvidence)
                    self.assertEqual(
                        evidence.response,
                        ValidatedStartResponse(
                            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                            job_ref="job:other",
                            analysis_kind_ref=ANALYSIS_KIND_REF,
                            provider_ref=PROVIDER_REF,
                            state="in_progress",
                            started_at=datetime(
                                2026,
                                7,
                                13,
                                12,
                                34,
                                56,
                                123456,
                                tzinfo=UTC,
                            ),
                            replayed=False,
                        ),
                    )
                self.assertNotIn("private", str(caught))
                self.assertNotIn("private", repr(caught))
                self.assertIsNone(caught.__cause__)
                self.assertIsNone(caught.__context__)
                traceback = caught.__traceback__
                found_run_one = False
                while traceback is not None:
                    if traceback.tb_frame.f_code.co_name == "run_one":
                        found_run_one = True
                        retained_locals = traceback.tb_frame.f_locals
                        for name in ("input_response", "job_input", "start_response"):
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            self.assertIsNot(type(retained), VerifiedCanonicalJobInput)
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.fail_command)

    async def test_fail_response_errors_retain_only_local_command_identity(self) -> None:
        cases = (
            (
                b"private malformed fail response",
                "invalid_fail_response:invalid_response_json",
                InvalidFailResponseEvidence,
            ),
            (
                _fail_response(failure_message="private returned failure text"),
                "drifting_fail_response:failure_message_mismatch",
                DriftingFailResponseEvidence,
            ),
        )
        for fail_response, reason, evidence_type in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _StrictProtocolClient(calls, fail_response=fail_response)
                processor = _StrictFailureProcessor(
                    calls,
                    AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                )

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("fail response error did not stop run_one")

                evidence = caught.reconciliation
                self.assertEqual(caught.reason, reason)
                self.assertIs(type(evidence), evidence_type)
                expected_body = canonical_json_bytes(
                    {
                        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                        "failure_code": FAILURE_CODE,
                        "failure_message": FAILURE_MESSAGE,
                        "schema_id": ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
                    }
                )
                self.assertEqual(client.fail_command.canonical_body, expected_body)  # type: ignore[union-attr]
                self.assertEqual(
                    evidence.provider_attempt_key,
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                self.assertEqual(evidence.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
                self.assertEqual(
                    evidence.terminal_command_sha256,
                    "sha256:" + sha256(expected_body).hexdigest(),
                )
                if type(evidence) is InvalidFailResponseEvidence:
                    self.assertEqual(
                        tuple(field.name for field in fields(evidence)),
                        (
                            "provider_attempt_key",
                            "execution_attempt_ref",
                            "terminal_command_sha256",
                        ),
                    )
                else:
                    self.assertIs(type(evidence), DriftingFailResponseEvidence)
                    self.assertEqual(
                        evidence.reason,
                        "failure_message_mismatch",
                    )
                    self.assertEqual(
                        tuple(field.name for field in fields(evidence)),
                        (
                            "reason",
                            "provider_attempt_key",
                            "execution_attempt_ref",
                            "terminal_command_sha256",
                        ),
                    )
                    for forbidden in ("response", "failure_code", "failure_message"):
                        self.assertFalse(hasattr(evidence, forbidden))
                self.assertNotIn("private", str(caught))
                self.assertNotIn("private", repr(caught))
                self.assertNotIn("private", repr(evidence))
                self.assertIsNone(caught.__cause__)
                self.assertIsNone(caught.__context__)
                traceback = caught.__traceback__
                found_run_one = False
                while traceback is not None:
                    if traceback.tb_frame.f_code.co_name == "run_one":
                        found_run_one = True
                        retained_locals = traceback.tb_frame.f_locals
                        for name in (
                            "fail_response",
                            "fail_command",
                            "outcome",
                            "failure_code",
                            "failure_message",
                        ):
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            self.assertIsNot(type(retained), PreparedAttemptFail)
                            self.assertIsNot(type(retained), AnalysisFailed)
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                            if type(retained) is str:
                                self.assertNotIn("private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "analysis.process", "attempt.fail"],
                )
                self.assertEqual(len(processor.requests), 1)


if __name__ == "__main__":
    unittest.main()
