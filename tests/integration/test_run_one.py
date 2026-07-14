from __future__ import annotations

from base64 import b64encode
from dataclasses import fields
from datetime import UTC, datetime
from hashlib import sha256
import unittest

from magnet_provider.attempt_identity import provider_attempt_key
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    ValidatedCompleteResponse,
    maximum_complete_result_bytes,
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
    AnalysisIndeterminate,
    AnalysisOutputExpectation,
    AnalysisProcessorIdentity,
    AnalysisReconciliationNeeded,
    AnalysisRequest,
    AnalysisSucceeded,
    ControllerValueError,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptUnavailable,
    FatalRunError,
    FailReconciliationNeeded,
    ExistingInProgress,
    ExistingTerminal,
    InvalidStartResponseEvidence,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InputReadUnavailable,
    JobInputReadUnavailable,
    ProviderJobNotFound,
    RunAuthority,
    RunOneDeliveryPolicy,
    SelectedJob,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
    StaleSelection,
    Submitted,
    TerminalReconciliationReason,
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
RESULT_SCHEMA_ID = "test.provider.analysis_result.v1"
CREATED_AT = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)
CANONICAL_INPUT = canonical_json_bytes(
    {
        "freeform_text": "private scientific input",
        "schema_id": JOB_INPUT_SCHEMA_ID,
    }
)
INPUT_FINGERPRINT = "sha256:" + sha256(CANONICAL_INPUT).hexdigest()
CANONICAL_RESULT = canonical_json_bytes({"observation": "opaque generic result"})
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


def _validated_start_response(
    *,
    state: str = "in_progress",
    job_ref: str = JOB_REF,
) -> ValidatedStartResponse:
    return ValidatedStartResponse(
        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        job_ref=job_ref,
        analysis_kind_ref=ANALYSIS_KIND_REF,
        provider_ref=PROVIDER_REF,
        state=state,
        started_at=datetime(2026, 7, 13, 12, 34, 56, 123456, tzinfo=UTC),
        replayed=False,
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


def _authority(
    *,
    maximum_result_bytes: int = len(CANONICAL_RESULT),
) -> RunAuthority:
    generation = _generation()
    return RunAuthority(
        generation=generation,
        generation_fingerprint=run_generation_fingerprint(generation),
        output_expectation=AnalysisOutputExpectation(
            result_schema_id=RESULT_SCHEMA_ID,
            maximum_result_bytes=maximum_result_bytes,
            allowed_failures=frozenset(
                {AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE)}
            ),
        ),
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


def _delivery_policy(
    *,
    maximum_input_read_deliveries: int = 1,
    maximum_start_deliveries: int = 1,
    maximum_terminal_deliveries: int = 1,
) -> RunOneDeliveryPolicy:
    return RunOneDeliveryPolicy(
        maximum_input_read_deliveries=maximum_input_read_deliveries,
        maximum_start_deliveries=maximum_start_deliveries,
        maximum_terminal_deliveries=maximum_terminal_deliveries,
    )


class _StrictProtocolClient:
    def __init__(
        self,
        calls: list[str],
        *,
        input_read_outcomes: (
            tuple[bytes | ProviderJobNotFound | JobInputReadUnavailable, ...] | None
        ) = None,
        start_outcomes: (
            tuple[
                bytes
                | ProviderJobNotFound
                | ExecutionAttemptUnavailable
                | ExecutionAttemptConflict,
                ...,
            ]
            | None
        ) = None,
        complete_outcomes: (
            tuple[
                bytes
                | ExecutionAttemptNotFound
                | ExecutionAttemptUnavailable
                | ExecutionAttemptConflict,
                ...,
            ]
            | None
        ) = None,
        fail_outcomes: (
            tuple[
                bytes
                | ExecutionAttemptNotFound
                | ExecutionAttemptUnavailable
                | ExecutionAttemptConflict,
                ...,
            ]
            | None
        ) = None,
    ) -> None:
        self._calls = calls
        self._input_read_outcomes = (
            (_input_response(),)
            if input_read_outcomes is None
            else input_read_outcomes
        )
        if not self._input_read_outcomes:
            raise AssertionError("input-read script must not be empty")
        self._start_outcomes = (
            (_start_response(),) if start_outcomes is None else start_outcomes
        )
        if not self._start_outcomes:
            raise AssertionError("start script must not be empty")
        self._complete_outcomes = (
            (_complete_response(),)
            if complete_outcomes is None
            else complete_outcomes
        )
        self._fail_outcomes = (
            (_fail_response(),) if fail_outcomes is None else fail_outcomes
        )
        if not self._complete_outcomes or not self._fail_outcomes:
            raise AssertionError("terminal scripts must not be empty")
        self.start_command: PreparedAttemptStart | None = None
        self.start_commands: list[PreparedAttemptStart] = []
        self.complete_command: PreparedAttemptComplete | None = None
        self.fail_command: PreparedAttemptFail | None = None
        self.complete_commands: list[PreparedAttemptComplete] = []
        self.fail_commands: list[PreparedAttemptFail] = []

    async def read_job_input(
        self,
        *,
        job_ref: str,
        analysis_kind_ref: str,
    ) -> bytes | ProviderJobNotFound | JobInputReadUnavailable:
        delivery_index = len(self._calls)
        if (
            self._calls != ["input.read"] * delivery_index
            or delivery_index >= len(self._input_read_outcomes)
            or job_ref != JOB_REF
            or analysis_kind_ref != ANALYSIS_KIND_REF
        ):
            raise AssertionError("unexpected input read")
        self._calls.append("input.read")
        return self._input_read_outcomes[delivery_index]

    async def start_attempt(
        self,
        command: PreparedAttemptStart,
        /,
    ) -> (
        bytes
        | ProviderJobNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
    ):
        delivery_index = len(self.start_commands)
        expected_calls = ["input.read"] * len(self._input_read_outcomes) + [
            "attempt.start"
        ] * delivery_index
        if (
            self._calls != expected_calls
            or delivery_index >= len(self._start_outcomes)
            or type(command) is not PreparedAttemptStart
        ):
            raise AssertionError("unexpected attempt start")
        self._calls.append("attempt.start")
        self.start_command = command
        self.start_commands.append(command)
        return self._start_outcomes[delivery_index]

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
    ):
        delivery_index = len(self.fail_commands)
        expected_calls = ["input.read"] * len(self._input_read_outcomes) + [
            "attempt.start"
        ] * len(self.start_commands) + ["analysis.process"] + [
            "attempt.fail"
        ] * delivery_index
        if (
            self._calls != expected_calls
            or delivery_index >= len(self._fail_outcomes)
            or type(command) is not PreparedAttemptFail
        ):
            raise AssertionError("unexpected attempt fail")
        self._calls.append("attempt.fail")
        self.fail_command = command
        self.fail_commands.append(command)
        return self._fail_outcomes[delivery_index]

    async def complete_attempt(
        self,
        command: PreparedAttemptComplete,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
    ):
        delivery_index = len(self.complete_commands)
        expected_calls = ["input.read"] * len(self._input_read_outcomes) + [
            "attempt.start"
        ] * len(self.start_commands) + ["analysis.process"] + [
            "attempt.complete"
        ] * delivery_index
        if (
            self._calls != expected_calls
            or delivery_index >= len(self._complete_outcomes)
            or type(command) is not PreparedAttemptComplete
        ):
            raise AssertionError("unexpected attempt complete")
        self._calls.append("attempt.complete")
        self.complete_command = command
        self.complete_commands.append(command)
        return self._complete_outcomes[delivery_index]


class _StrictAnalysisProcessor:
    def __init__(
        self,
        calls: list[str],
        outcome: AnalysisSucceeded | AnalysisFailed | AnalysisIndeterminate,
    ) -> None:
        self._calls = calls
        self._outcome = outcome
        self.requests: list[AnalysisRequest] = []
        self.identity = AnalysisProcessorIdentity(
            analysis_kind_ref=ANALYSIS_KIND_REF,
            provider_release_fingerprint=RELEASE_FINGERPRINT,
        )

    async def process(
        self,
        request: AnalysisRequest,
        /,
    ) -> AnalysisSucceeded | AnalysisFailed | AnalysisIndeterminate:
        input_read_count = self._calls.count("input.read")
        start_count = self._calls.count("attempt.start")
        expected_calls = ["input.read"] * input_read_count + [
            "attempt.start"
        ] * start_count
        if (
            self._calls != expected_calls
            or input_read_count < 1
            or start_count < 1
            or type(request) is not AnalysisRequest
        ):
            raise AssertionError("unexpected analysis call")
        self._calls.append("analysis.process")
        self.requests.append(request)
        return self._outcome


class RunOneLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_unavailable_start_closes_by_commit_certainty(self) -> None:
        cases = (
            (
                (
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
                StartNotDelivered,
            ),
            (
                (
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
                StartReconciliationNeeded,
            ),
        )
        for certainties, expected_type in cases:
            with self.subTest(
                certainties=tuple(certainty.value for certainty in certainties)
            ):
                calls: list[str] = []
                start_outcomes = tuple(
                    ExecutionAttemptUnavailable(certainty)
                    for certainty in certainties
                )
                client = _StrictProtocolClient(calls, start_outcomes=start_outcomes)
                processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

                result = await run_one(
                    _selection(),
                    authority=_authority(),
                    delivery_policy=_delivery_policy(maximum_start_deliveries=2),
                    provider_client=client,
                    analysis_processor=processor,
                )

                self.assertEqual(
                    tuple(field.name for field in fields(start_outcomes[0])),
                    ("commit_certainty",),
                )
                self.assertIs(type(result), expected_type)
                self.assertEqual(
                    tuple(field.name for field in fields(result)),
                    ("provider_attempt_key",),
                )
                self.assertEqual(
                    result.provider_attempt_key,
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                self.assertIs(client.start_commands[0], client.start_commands[1])
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "attempt.start"],
                )
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

        with self.assertRaises(ControllerValueError) as caught:
            ExecutionAttemptUnavailable("commit_possible")  # type: ignore[arg-type]
        self.assertEqual(
            caught.exception.reason,
            "execution_attempt_commit_certainty",
        )

        calls: list[str] = []
        forged_outcome = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
        )
        object.__setattr__(
            forged_outcome,
            "commit_certainty",
            "private forged certainty",
        )
        client = _StrictProtocolClient(calls, start_outcomes=(forged_outcome,))
        processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())
        try:
            await run_one(
                _selection(),
                authority=_authority(),
                delivery_policy=_delivery_policy(),
                provider_client=client,
                analysis_processor=processor,
            )
        except FatalRunError as exc:
            caught = exc
        else:
            self.fail("forged start certainty must be fatal")
        self.assertEqual(
            caught.reason,
            "execution_attempt_commit_certainty",
        )
        self.assertEqual(
            caught.reconciliation,
            StartReconciliationNeeded(
                client.start_command.provider_attempt_key  # type: ignore[union-attr]
            ),
        )
        self.assertEqual(calls, ["input.read", "attempt.start"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)
        self.assertIsNone(caught.__cause__)
        self.assertIsNone(caught.__context__)
        found_run_one = False
        traceback = caught.__traceback__
        while traceback is not None:
            if traceback.tb_frame.f_code.co_name == "run_one":
                found_run_one = True
                retained_locals = traceback.tb_frame.f_locals
                for name in (
                    "analysis_processor",
                    "provider_client",
                    "job_input",
                    "start_outcome",
                    "certainty",
                ):
                    self.assertNotIn(name, retained_locals)
                self.assertNotIn("private forged certainty", repr(retained_locals))
            traceback = traceback.tb_next
        self.assertTrue(found_run_one)

    async def test_authoritative_start_outcomes_close_without_analysis(self) -> None:
        cases = (
            ProviderJobNotFound(),
            ExecutionAttemptConflict(),
        )
        for start_outcome in cases:
            with self.subTest(outcome_type=type(start_outcome).__name__):
                calls: list[str] = []
                client = _StrictProtocolClient(calls, start_outcomes=(start_outcome,))
                processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

                result = await run_one(
                    _selection(),
                    authority=_authority(),
                    delivery_policy=_delivery_policy(),
                    provider_client=client,
                    analysis_processor=processor,
                )

                self.assertEqual(fields(start_outcome), ())
                if type(start_outcome) is ExecutionAttemptConflict:
                    self.assertIs(type(result), StartConflict)
                    self.assertEqual(
                        tuple(field.name for field in fields(result)),
                        ("provider_attempt_key",),
                    )
                    self.assertEqual(
                        result.provider_attempt_key,
                        client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                    )
                else:
                    self.assertEqual(result, StaleSelection("start"))
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_uncertain_start_retry_accepts_authoritative_resolution(self) -> None:
        cases = (
            (_start_response(replayed=True), ExistingInProgress),
            (ProviderJobNotFound(), StaleSelection),
            (ExecutionAttemptConflict(), StartConflict),
        )
        for authoritative_outcome, expected_type in cases:
            with self.subTest(outcome_type=type(authoritative_outcome).__name__):
                calls: list[str] = []
                client = _StrictProtocolClient(
                    calls,
                    start_outcomes=(
                        ExecutionAttemptUnavailable(
                            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                        ),
                        authoritative_outcome,
                    ),
                )
                processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

                result = await run_one(
                    _selection(),
                    authority=_authority(),
                    delivery_policy=_delivery_policy(maximum_start_deliveries=2),
                    provider_client=client,
                    analysis_processor=processor,
                )

                self.assertIs(type(result), expected_type)
                if type(result) is StaleSelection:
                    self.assertEqual(result.stage, "start")
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "attempt.start"],
                )
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_uncertain_start_retry_opens_fresh_analysis_once(self) -> None:
        calls: list[str] = []
        client = _StrictProtocolClient(
            calls,
            start_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                _start_response(),
            ),
        )
        processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

        result = await run_one(
            _selection(),
            authority=_authority(),
            delivery_policy=_delivery_policy(maximum_start_deliveries=2),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertEqual(len(processor.requests), 1)
        self.assertIs(client.start_commands[0], client.start_commands[1])
        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "attempt.start", "analysis.process"],
        )
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_missing_provider_job_closes_as_stale_at_input_read(self) -> None:
        calls: list[str] = []
        client_outcome = ProviderJobNotFound()
        client = _StrictProtocolClient(calls, input_read_outcomes=(client_outcome,))
        processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

        result = await run_one(
            _selection(),
            authority=_authority(),
            delivery_policy=_delivery_policy(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(fields(client_outcome), ())
        self.assertEqual(result, StaleSelection("input_read"))
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_input_read_unavailability_retries_to_exact_exhaustion(self) -> None:
        calls: list[str] = []
        client_outcomes = (JobInputReadUnavailable(), JobInputReadUnavailable())
        client = _StrictProtocolClient(calls, input_read_outcomes=client_outcomes)
        processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())
        authority = _authority()

        result = await run_one(
            _selection(),
            authority=authority,
            delivery_policy=_delivery_policy(maximum_input_read_deliveries=2),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(fields(client_outcomes[0]), ())
        self.assertIs(type(result), InputReadUnavailable)
        self.assertEqual(
            tuple(field.name for field in fields(result)),
            ("provider_attempt_key",),
        )
        self.assertEqual(
            result.provider_attempt_key,
            provider_attempt_key(
                provider_ref=PROVIDER_REF,
                run_generation_fingerprint=authority.generation_fingerprint,
                job_ref=JOB_REF,
                input_fingerprint=INPUT_FINGERPRINT,
            ),
        )
        self.assertEqual(calls, ["input.read", "input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_input_read_unavailability_retries_to_valid_input(self) -> None:
        calls: list[str] = []
        unavailable = JobInputReadUnavailable()
        client = _StrictProtocolClient(
            calls,
            input_read_outcomes=(unavailable, _input_response()),
            start_outcomes=(ProviderJobNotFound(),),
        )
        processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

        result = await run_one(
            _selection(),
            authority=_authority(),
            delivery_policy=_delivery_policy(maximum_input_read_deliveries=2),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(result, StaleSelection("start"))
        self.assertEqual(calls, ["input.read", "input.read", "attempt.start"])
        self.assertIsNotNone(client.start_command)
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_delivery_policy_rejects_invalid_limits_and_carriers(self) -> None:
        for maximum in (True, 0, 1.0):
            with self.subTest(maximum=maximum):
                with self.assertRaises(ControllerValueError) as caught:
                    _delivery_policy(  # type: ignore[arg-type]
                        maximum_input_read_deliveries=maximum
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "maximum_input_read_deliveries",
                )
                with self.assertRaises(ControllerValueError) as caught:
                    _delivery_policy(  # type: ignore[arg-type]
                        maximum_start_deliveries=maximum
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "maximum_start_deliveries",
                )
                with self.assertRaises(ControllerValueError) as caught:
                    _delivery_policy(  # type: ignore[arg-type]
                        maximum_terminal_deliveries=maximum
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "maximum_terminal_deliveries",
                )

        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())
        with self.assertRaises(FatalRunError) as caught:
            await run_one(
                _selection(),
                authority=_authority(),
                delivery_policy=object(),  # type: ignore[arg-type]
                provider_client=client,
                analysis_processor=processor,
            )
        self.assertEqual(caught.exception.reason, "delivery_policy_type")
        self.assertEqual(calls, [])

    async def test_invalid_input_read_outcomes_detach_controller_traceback(
        self,
    ) -> None:
        cases = (
            (
                b"private malformed input response",
                "invalid_job_input_response:invalid_response_json",
            ),
            (object(), "invalid_job_input_response:response_type"),
        )
        for input_read_outcome, reason in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _StrictProtocolClient(
                    calls,
                    input_read_outcomes=(input_read_outcome,),  # type: ignore[arg-type]
                )
                processor = _StrictAnalysisProcessor(calls, AnalysisIndeterminate())

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(
                            maximum_input_read_deliveries=3
                        ),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("invalid input-read outcome did not stop run_one")

                self.assertEqual(caught.reason, reason)
                self.assertIsNone(caught.reconciliation)
                self.assertIsNone(caught.__cause__)
                self.assertIsNone(caught.__context__)
                self.assertNotIn("private", str(caught))
                self.assertNotIn("private", repr(caught))
                traceback = caught.__traceback__
                found_run_one = False
                while traceback is not None:
                    if traceback.tb_frame.f_code.co_name == "run_one":
                        found_run_one = True
                        retained_locals = traceback.tb_frame.f_locals
                        for name in (
                            "analysis_processor",
                            "provider_client",
                            "input_read_outcome",
                            "job_input",
                        ):
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(calls, ["input.read"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.start_command)
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_indeterminate_analysis_holds_without_terminal_submission(
        self,
    ) -> None:
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        outcome = AnalysisIndeterminate()
        processor = _StrictAnalysisProcessor(calls, outcome)

        result = await run_one(
            _selection(),
            authority=_authority(),
            delivery_policy=_delivery_policy(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(tuple(fields(outcome)), ())
        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertEqual(
            result.provider_attempt_key,
            client.start_command.provider_attempt_key,  # type: ignore[union-attr]
        )
        self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process"],
        )
        self.assertEqual(len(processor.requests), 1)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    def test_complete_drift_evidence_owns_a_revalidated_response_copy(self) -> None:
        source = ValidatedCompleteResponse(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            analysis_result_ref=ANALYSIS_RESULT_REF,
            result_schema_id=RESULT_SCHEMA_ID,
            result_fingerprint=RESULT_FINGERPRINT,
            result_byte_length=len(CANONICAL_RESULT) + 1,
            committed_at=datetime(2026, 7, 13, 12, 35, tzinfo=UTC),
            replayed=False,
        )
        evidence = DriftingCompleteResponseEvidence(
            "magnet-provider.v1:" + "3" * 64,
            EXECUTION_ATTEMPT_REF,
            "sha256:" + "4" * 64,
            source,
        )
        object.__setattr__(source, "result_schema_id", "mutated")
        self.assertEqual(evidence.response.result_schema_id, RESULT_SCHEMA_ID)

        fatal = FatalRunError(
            "drifting_complete_response:result_byte_length_mismatch",
            reconciliation=evidence,
        )
        object.__setattr__(evidence.response, "result_schema_id", "mutated")
        self.assertEqual(fatal.reconciliation.response.result_schema_id, RESULT_SCHEMA_ID)

        object.__setattr__(evidence.response, "execution_attempt_ref", "invalid")
        with self.assertRaises(ControllerValueError):
            FatalRunError(
                "drifting_complete_response:result_byte_length_mismatch",
                reconciliation=evidence,
            )

    def test_run_authority_owns_its_output_expectation(self) -> None:
        generation = _generation()
        source = AnalysisOutputExpectation(
            result_schema_id=RESULT_SCHEMA_ID,
            maximum_result_bytes=len(CANONICAL_RESULT),
            allowed_failures=frozenset(),
        )
        authority = RunAuthority(
            generation=generation,
            generation_fingerprint=run_generation_fingerprint(generation),
            output_expectation=source,
        )

        object.__setattr__(source, "result_schema_id", "test.provider.mutated.v1")
        object.__setattr__(source, "maximum_result_bytes", 1)

        self.assertEqual(authority.output_expectation.result_schema_id, RESULT_SCHEMA_ID)
        self.assertEqual(
            authority.output_expectation.maximum_result_bytes,
            len(CANONICAL_RESULT),
        )
        self.assertEqual(authority.output_expectation.allowed_failures, frozenset())
        transport_maximum = maximum_complete_result_bytes(
            result_schema_id=RESULT_SCHEMA_ID
        )
        exact_expectation = AnalysisOutputExpectation(
            result_schema_id=RESULT_SCHEMA_ID,
            maximum_result_bytes=transport_maximum,
            allowed_failures=frozenset(),
        )
        self.assertEqual(exact_expectation.maximum_result_bytes, transport_maximum)
        with self.assertRaises(ControllerValueError) as caught:
            AnalysisOutputExpectation(
                result_schema_id=RESULT_SCHEMA_ID,
                maximum_result_bytes=transport_maximum + 1,
                allowed_failures=frozenset(),
            )
        self.assertEqual(caught.exception.reason, "maximum_result_bytes")

    def test_fail_evidence_is_copied_and_revalidated_by_fatal_error(self) -> None:
        evidence = DriftingFailResponseEvidence(
            "failure_message_mismatch",
            "magnet-provider.v1:" + "3" * 64,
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
            "magnet-provider.v1:" + "3" * 64,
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
        allowed_failure = next(iter(authority.output_expectation.allowed_failures))
        generation_fingerprint = authority.generation_fingerprint
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        # The processor and authority are deliberately constructed separately;
        # equality of their pair is policy binding, not shared fake state.
        processor_outcome = AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE)
        self.assertIsNot(processor_outcome, allowed_failure)
        processor = _StrictAnalysisProcessor(calls, processor_outcome)

        result = await run_one(
            _selection(),
            authority=authority,
            delivery_policy=_delivery_policy(),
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
        self.assertIs(type(result), Submitted)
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

    async def test_fresh_attempt_submits_one_exact_authorized_success(self) -> None:
        authority = _authority()
        generation_fingerprint = authority.generation_fingerprint
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        # Policy and processor output are independent values; the controller
        # binds them by exact schema and byte ceiling, not shared fixture state.
        processor_outcome = AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)
        processor = _StrictAnalysisProcessor(calls, processor_outcome)

        result = await run_one(
            _selection(),
            authority=authority,
            delivery_policy=_delivery_policy(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process", "attempt.complete"],
        )
        self.assertEqual(
            client.start_command.provider_attempt_key,  # type: ignore[union-attr]
            provider_attempt_key(
                provider_ref=PROVIDER_REF,
                run_generation_fingerprint=generation_fingerprint,
                job_ref=JOB_REF,
                input_fingerprint=INPUT_FINGERPRINT,
            ),
        )
        self.assertEqual(len(processor.requests), 1)
        self.assertIsNone(client.fail_command)
        self.assertIsNotNone(client.complete_command)
        self.assertEqual(
            client.complete_command.canonical_body,  # type: ignore[union-attr]
            canonical_json_bytes(
                {
                    "canonical_result_base64": b64encode(CANONICAL_RESULT).decode(
                        "ascii"
                    ),
                    "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                    "result_schema_id": RESULT_SCHEMA_ID,
                    "schema_id": ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertIs(type(result), Submitted)
        self.assertIs(type(result.receipt), AttemptCompleteReceipt)
        self.assertEqual(result.receipt.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(result.receipt.analysis_result_ref, ANALYSIS_RESULT_REF)
        self.assertEqual(
            result.receipt.committed_at,
            datetime(2026, 7, 13, 12, 35, tzinfo=UTC),
        )
        self.assertFalse(result.receipt.replayed)
        for forbidden in (
            "canonical_result",
            "result_schema_id",
            "result_fingerprint",
            "result_byte_length",
        ):
            self.assertFalse(hasattr(result, forbidden))
            self.assertFalse(hasattr(result.receipt, forbidden))

    async def test_one_delivery_terminal_outcomes_preserve_intent(self) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                CompleteReconciliationNeeded,
                "attempt.complete",
            ),
            (
                AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                FailReconciliationNeeded,
                "attempt.fail",
            ),
        )
        facts = (
            (
                ExecutionAttemptNotFound(),
                TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND,
                (),
            ),
            (
                ExecutionAttemptConflict(),
                TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
                (),
            ),
            (
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
                TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
                ("commit_certainty",),
            ),
            (
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                ("commit_certainty",),
            ),
        )
        for terminal_outcome, _reason, expected_fields in facts:
            self.assertEqual(
                tuple(field.name for field in fields(terminal_outcome)),
                expected_fields,
            )
        for result_type in (CompleteReconciliationNeeded, FailReconciliationNeeded):
            self.assertEqual(
                tuple(field.name for field in fields(result_type)),
                (
                    "reason",
                    "provider_attempt_key",
                    "execution_attempt_ref",
                    "terminal_command_sha256",
                ),
            )
        for analysis_outcome, result_type, terminal_call in cases:
            for terminal_outcome, reason, _expected_fields in facts:
                with self.subTest(
                    intent=result_type.__name__,
                    reason=reason.value,
                ):
                    calls: list[str] = []
                    if result_type is CompleteReconciliationNeeded:
                        client = _StrictProtocolClient(
                            calls,
                            complete_outcomes=(terminal_outcome,),
                        )
                    else:
                        client = _StrictProtocolClient(
                            calls,
                            fail_outcomes=(terminal_outcome,),
                        )
                    processor = _StrictAnalysisProcessor(calls, analysis_outcome)

                    result = await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(),
                        provider_client=client,
                        analysis_processor=processor,
                    )

                    self.assertIs(type(result), result_type)
                    self.assertIs(result.reason, reason)
                    self.assertEqual(
                        result.provider_attempt_key,
                        client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                    )
                    terminal_command = (
                        client.complete_command
                        if result_type is CompleteReconciliationNeeded
                        else client.fail_command
                    )
                    self.assertIsNotNone(terminal_command)
                    self.assertEqual(
                        result.execution_attempt_ref,
                        terminal_command.execution_attempt_ref,  # type: ignore[union-attr]
                    )
                    self.assertEqual(
                        result.terminal_command_sha256,
                        "sha256:"
                        + sha256(
                            terminal_command.canonical_body  # type: ignore[union-attr]
                        ).hexdigest(),
                    )
                    self.assertEqual(
                        calls,
                        ["input.read", "attempt.start", "analysis.process", terminal_call],
                    )
                    if result_type is CompleteReconciliationNeeded:
                        self.assertIsNone(client.fail_command)
                    else:
                        self.assertIsNone(client.complete_command)

    async def test_terminal_retry_reuses_exact_command_to_matching_replay(self) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                "attempt.complete",
                _complete_response(replayed=True),
            ),
            (
                AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                "attempt.fail",
                _fail_response(replayed=True),
            ),
        )
        unavailable = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        )
        for analysis_outcome, terminal_call, replay_response in cases:
            with self.subTest(terminal_call=terminal_call):
                calls: list[str] = []
                terminal_outcomes = (unavailable, replay_response)
                if terminal_call == "attempt.complete":
                    client = _StrictProtocolClient(
                        calls,
                        complete_outcomes=terminal_outcomes,
                    )
                else:
                    client = _StrictProtocolClient(
                        calls,
                        fail_outcomes=terminal_outcomes,
                    )
                processor = _StrictAnalysisProcessor(calls, analysis_outcome)

                result = await run_one(
                    _selection(),
                    authority=_authority(),
                    delivery_policy=_delivery_policy(
                        maximum_terminal_deliveries=2
                    ),
                    provider_client=client,
                    analysis_processor=processor,
                )

                self.assertIs(type(result), Submitted)
                self.assertTrue(result.receipt.replayed)
                terminal_commands = (
                    client.complete_commands
                    if terminal_call == "attempt.complete"
                    else client.fail_commands
                )
                self.assertEqual(len(terminal_commands), 2)
                self.assertIs(terminal_commands[0], terminal_commands[1])
                self.assertEqual(
                    calls,
                    [
                        "input.read",
                        "attempt.start",
                        "analysis.process",
                        terminal_call,
                        terminal_call,
                    ],
                )
                if terminal_call == "attempt.complete":
                    self.assertEqual(client.fail_commands, [])
                else:
                    self.assertEqual(client.complete_commands, [])

    async def test_terminal_retry_closes_with_monotonic_certainty(self) -> None:
        unavailable_proven = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
        )
        unavailable_possible = ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
        )
        scripts = (
            (
                (unavailable_proven, unavailable_proven),
                TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            ),
            (
                (unavailable_possible, unavailable_proven),
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            ),
            (
                (unavailable_possible, ExecutionAttemptNotFound()),
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            ),
            (
                (unavailable_possible, ExecutionAttemptConflict()),
                TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
            ),
        )
        intents = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                CompleteReconciliationNeeded,
                "attempt.complete",
            ),
            (
                AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                FailReconciliationNeeded,
                "attempt.fail",
            ),
        )
        for analysis_outcome, result_type, terminal_call in intents:
            for terminal_outcomes, expected_reason in scripts:
                with self.subTest(
                    intent=result_type.__name__,
                    reason=expected_reason.value,
                ):
                    calls: list[str] = []
                    if result_type is CompleteReconciliationNeeded:
                        client = _StrictProtocolClient(
                            calls,
                            complete_outcomes=terminal_outcomes,
                        )
                    else:
                        client = _StrictProtocolClient(
                            calls,
                            fail_outcomes=terminal_outcomes,
                        )
                    processor = _StrictAnalysisProcessor(calls, analysis_outcome)

                    result = await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(
                            maximum_terminal_deliveries=2
                        ),
                        provider_client=client,
                        analysis_processor=processor,
                    )

                    self.assertIs(type(result), result_type)
                    self.assertIs(result.reason, expected_reason)
                    terminal_commands = (
                        client.complete_commands
                        if result_type is CompleteReconciliationNeeded
                        else client.fail_commands
                    )
                    self.assertEqual(len(terminal_commands), 2)
                    self.assertIs(terminal_commands[0], terminal_commands[1])
                    self.assertEqual(
                        calls,
                        [
                            "input.read",
                            "attempt.start",
                            "analysis.process",
                            terminal_call,
                            terminal_call,
                        ],
                    )

    async def test_forged_terminal_certainty_is_fatal_and_conservative(self) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                CompleteReconciliationNeeded,
                "attempt.complete",
            ),
            (
                AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                FailReconciliationNeeded,
                "attempt.fail",
            ),
        )
        for analysis_outcome, reconciliation_type, terminal_call in cases:
            with self.subTest(intent=reconciliation_type.__name__):
                calls: list[str] = []
                forged_outcome = ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                )
                object.__setattr__(
                    forged_outcome,
                    "commit_certainty",
                    "private forged terminal certainty",
                )
                if reconciliation_type is CompleteReconciliationNeeded:
                    client = _StrictProtocolClient(
                        calls,
                        complete_outcomes=(forged_outcome,),
                    )
                else:
                    client = _StrictProtocolClient(
                        calls,
                        fail_outcomes=(forged_outcome,),
                    )
                processor = _StrictAnalysisProcessor(calls, analysis_outcome)

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("forged terminal certainty must be fatal")

                self.assertEqual(
                    caught.reason,
                    "execution_attempt_commit_certainty",
                )
                reconciliation = caught.reconciliation
                self.assertIs(type(reconciliation), reconciliation_type)
                self.assertIs(
                    reconciliation.reason,
                    TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                )
                self.assertEqual(
                    reconciliation.provider_attempt_key,
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                terminal_command = (
                    client.complete_command
                    if reconciliation_type is CompleteReconciliationNeeded
                    else client.fail_command
                )
                self.assertIsNotNone(terminal_command)
                self.assertEqual(
                    reconciliation.execution_attempt_ref,
                    terminal_command.execution_attempt_ref,  # type: ignore[union-attr]
                )
                self.assertEqual(
                    reconciliation.terminal_command_sha256,
                    "sha256:"
                    + sha256(
                        terminal_command.canonical_body  # type: ignore[union-attr]
                    ).hexdigest(),
                )
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "analysis.process", terminal_call],
                )
                self.assertIsNone(caught.__cause__)
                self.assertIsNone(caught.__context__)
                found_run_one = False
                traceback = caught.__traceback__
                while traceback is not None:
                    if traceback.tb_frame.f_code.co_name == "run_one":
                        found_run_one = True
                        retained_locals = traceback.tb_frame.f_locals
                        for name in (
                            "analysis_processor",
                            "provider_client",
                            "complete_outcome",
                            "complete_command",
                            "fail_outcome",
                            "fail_command",
                            "outcome",
                            "failure_code",
                            "failure_message",
                        ):
                            self.assertNotIn(name, retained_locals)
                        self.assertNotIn(
                            "private forged terminal certainty",
                            repr(retained_locals),
                        )
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                if reconciliation_type is CompleteReconciliationNeeded:
                    self.assertIsNone(client.fail_command)
                else:
                    self.assertIsNone(client.complete_command)

    def test_terminal_reconciliation_reason_is_closed(self) -> None:
        for result_type in (CompleteReconciliationNeeded, FailReconciliationNeeded):
            with self.subTest(result_type=result_type.__name__):
                with self.assertRaises(ControllerValueError) as caught:
                    result_type(
                        reason="execution_attempt_not_found",  # type: ignore[arg-type]
                        provider_attempt_key="magnet-provider.v1:" + "1" * 64,
                        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                        terminal_command_sha256="sha256:" + "2" * 64,
                    )

                self.assertEqual(
                    caught.exception.reason,
                    "terminal_reconciliation_reason",
                )

                source = result_type(
                    reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                    provider_attempt_key="magnet-provider.v1:" + "1" * 64,
                    execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                    terminal_command_sha256="sha256:" + "2" * 64,
                )
                fatal = FatalRunError("test", reconciliation=source)
                object.__setattr__(source, "reason", "mutated")
                self.assertIs(
                    fatal.reconciliation.reason,  # type: ignore[union-attr]
                    TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                )
                with self.assertRaises(ControllerValueError):
                    FatalRunError("test", reconciliation=source)

    async def test_unauthorized_success_stops_before_terminal_submission(self) -> None:
        cases = (
            (
                AnalysisSucceeded("test.provider.other_result.v1", CANONICAL_RESULT),
                "analysis_result_schema_not_allowed",
                _authority(),
            ),
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                "analysis_result_too_large",
                _authority(maximum_result_bytes=len(CANONICAL_RESULT) - 1),
            ),
        )
        for outcome, reason, authority in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _StrictProtocolClient(calls)
                processor = _StrictAnalysisProcessor(calls, outcome)

                with self.assertRaises(FatalRunError) as caught:
                    await run_one(
                        _selection(),
                        authority=authority,
                        delivery_policy=_delivery_policy(),
                        provider_client=client,
                        analysis_processor=processor,
                    )

                self.assertEqual(caught.exception.reason, reason)
                self.assertIs(
                    type(caught.exception.reconciliation),
                    AnalysisReconciliationNeeded,
                )
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "analysis.process"],
                )
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_invalid_analysis_carriers_leave_no_result_bytes_in_traceback(
        self,
    ) -> None:
        forged_success = AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)
        object.__setattr__(forged_success, "canonical_result", bytearray(b"private"))
        cases = (
            (object(), "analysis_outcome_type"),
            (forged_success, "invalid_analysis_result"),
        )
        for outcome, reason in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _StrictProtocolClient(calls)
                processor = _StrictAnalysisProcessor(calls, outcome)  # type: ignore[arg-type]

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("invalid analysis carrier did not stop run_one")

                self.assertEqual(caught.reason, reason)
                self.assertIs(type(caught.reconciliation), AnalysisReconciliationNeeded)
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "analysis.process"],
                )
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)
                self.assertIsNone(caught.__cause__)
                self.assertIsNone(caught.__context__)
                traceback = caught.__traceback__
                found_run_one = False
                while traceback is not None:
                    if traceback.tb_frame.f_code.co_name == "run_one":
                        found_run_one = True
                        retained_locals = traceback.tb_frame.f_locals
                        for name in (
                            "analysis_processor",
                            "outcome",
                            "outcome_schema_id",
                            "canonical_result",
                        ):
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            self.assertIsNot(type(retained), AnalysisSucceeded)
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                            if type(retained) is bytearray:
                                self.assertNotIn(b"private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)

    async def test_unapproved_failure_stops_without_terminal_submission(self) -> None:
        calls: list[str] = []
        client = _StrictProtocolClient(calls)
        processor = _StrictAnalysisProcessor(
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
                delivery_policy=_delivery_policy(),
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
                    start_outcomes=(_start_response(state=state, replayed=True),),
                )
                processor = _StrictAnalysisProcessor(
                    calls,
                    AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                )

                result = await run_one(
                    _selection(),
                    authority=_authority(),
                    delivery_policy=_delivery_policy(),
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
        processor = _StrictAnalysisProcessor(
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
                delivery_policy=_delivery_policy(),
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
                None,
            ),
            (
                _start_response(job_ref="job:other"),
                "drifting_start_response:job_ref_mismatch",
                DriftingStartResponseEvidence,
                _validated_start_response(job_ref="job:other"),
            ),
            (
                _start_response(state="succeeded"),
                "drifting_start_response:fresh_terminal_state",
                DriftingStartResponseEvidence,
                _validated_start_response(state="succeeded"),
            ),
            (
                _start_response(state="failed"),
                "drifting_start_response:fresh_terminal_state",
                DriftingStartResponseEvidence,
                _validated_start_response(state="failed"),
            ),
        )
        for (
            start_response,
            reason,
            evidence_type,
            expected_response,
        ) in cases:
            with self.subTest(
                reason=reason,
                state=(None if expected_response is None else expected_response.state),
            ):
                calls: list[str] = []
                client = _StrictProtocolClient(
                    calls,
                    start_outcomes=(
                        ExecutionAttemptUnavailable(
                            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                        ),
                        start_response,
                    ),
                )
                processor = _StrictAnalysisProcessor(
                    calls,
                    AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                )

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(maximum_start_deliveries=2),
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
                    self.assertIsNotNone(expected_response)
                    self.assertEqual(evidence.response, expected_response)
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
                        for name in (
                            "analysis_processor",
                            "provider_client",
                            "input_read_outcome",
                            "job_input",
                            "start_outcome",
                        ):
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            self.assertIsNot(type(retained), VerifiedCanonicalJobInput)
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "attempt.start"],
                )
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_complete_response_errors_retain_only_safe_reconciliation(
        self,
    ) -> None:
        cases = (
            (
                b"private malformed complete response",
                "invalid_complete_response:invalid_response_json",
                InvalidCompleteResponseEvidence,
            ),
            (
                _complete_response(
                    result_byte_length=len(CANONICAL_RESULT) + 1,
                ),
                "drifting_complete_response:result_byte_length_mismatch",
                DriftingCompleteResponseEvidence,
            ),
        )
        for complete_response, reason, evidence_type in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _StrictProtocolClient(
                    calls,
                    complete_outcomes=(complete_response,),
                )
                processor = _StrictAnalysisProcessor(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                )

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("complete response error did not stop run_one")

                expected_body = canonical_json_bytes(
                    {
                        "canonical_result_base64": b64encode(
                            CANONICAL_RESULT
                        ).decode("ascii"),
                        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                        "result_schema_id": RESULT_SCHEMA_ID,
                        "schema_id": ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
                    }
                )
                evidence = caught.reconciliation
                self.assertEqual(caught.reason, reason)
                self.assertIs(type(evidence), evidence_type)
                self.assertEqual(
                    evidence.provider_attempt_key,
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                self.assertEqual(evidence.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
                self.assertEqual(
                    evidence.terminal_command_sha256,
                    "sha256:" + sha256(expected_body).hexdigest(),
                )
                self.assertEqual(
                    client.complete_command.canonical_body,  # type: ignore[union-attr]
                    expected_body,
                )
                if type(evidence) is InvalidCompleteResponseEvidence:
                    self.assertEqual(
                        tuple(field.name for field in fields(evidence)),
                        (
                            "provider_attempt_key",
                            "execution_attempt_ref",
                            "terminal_command_sha256",
                        ),
                    )
                    self.assertFalse(hasattr(evidence, "response"))
                else:
                    self.assertIs(type(evidence), DriftingCompleteResponseEvidence)
                    self.assertEqual(
                        tuple(field.name for field in fields(evidence)),
                        (
                            "provider_attempt_key",
                            "execution_attempt_ref",
                            "terminal_command_sha256",
                            "response",
                        ),
                    )
                    self.assertEqual(
                        evidence.response,
                        ValidatedCompleteResponse(
                            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                            analysis_result_ref=ANALYSIS_RESULT_REF,
                            result_schema_id=RESULT_SCHEMA_ID,
                            result_fingerprint=RESULT_FINGERPRINT,
                            result_byte_length=len(CANONICAL_RESULT) + 1,
                            committed_at=datetime(
                                2026,
                                7,
                                13,
                                12,
                                35,
                                tzinfo=UTC,
                            ),
                            replayed=False,
                        ),
                    )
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
                            "provider_client",
                            "complete_outcome",
                            "complete_command",
                            "analysis_processor",
                            "outcome",
                            "outcome_schema_id",
                            "canonical_result",
                        ):
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            self.assertIsNot(type(retained), PreparedAttemptComplete)
                            self.assertIsNot(type(retained), AnalysisSucceeded)
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(
                    calls,
                    [
                        "input.read",
                        "attempt.start",
                        "analysis.process",
                        "attempt.complete",
                    ],
                )
                self.assertEqual(len(processor.requests), 1)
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
                client = _StrictProtocolClient(calls, fail_outcomes=(fail_response,))
                processor = _StrictAnalysisProcessor(
                    calls,
                    AnalysisFailed(FAILURE_CODE, FAILURE_MESSAGE),
                )

                try:
                    await run_one(
                        _selection(),
                        authority=_authority(),
                        delivery_policy=_delivery_policy(),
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
                            "fail_outcome",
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
