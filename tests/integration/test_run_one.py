"""Prove one selected Job's ordered Attempt effects and reconciliation races."""

from __future__ import annotations

import ast
import asyncio
from base64 import b64encode
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
import logging
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisFailed,
    AnalysisIndeterminate,
    AnalysisOutcome,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
    ClassifiedAnalysisFailure,
    ProviderAnalysisProcessor,
    ReportedFailurePublication,
    RunAuthority,
)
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
    prepare_attempt_fail,
)
from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
    AttemptProgressPhase,
    AttemptProgressReporter,
    PreparedAttemptProgress,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.attempt_start import (
    ATTEMPT_START_REQUEST_SCHEMA_ID,
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    PreparedAttemptStart,
    StartDisposition,
)
from magnet_provider.canonical_json import canonical_json_bytes
import magnet_provider.controller as _controller
from magnet_provider.controller import run_one
from magnet_provider.run_outcome import (
    AnalysisProcessorUnavailable,
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    AttemptExpired,
    AttemptObservationGapExpired,
    CompleteReconciliationNeeded,
    DriftingStartResponseEvidence,
    FatalRunError,
    FailReconciliationNeeded,
    ExistingInProgress,
    ExistingTerminal,
    InvalidStartResponseEvidence,
    InputReadUnavailable,
    JobCancelled,
    SelectionNotAdmitted,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
    StaleSelection,
    TerminalReconciliationReason,
)
from magnet_provider.job_feed import SelectedJob
from magnet_provider.job_input import (
    JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
    JOB_INPUT_SCHEMA_ID,
    AdmittedFeedInputFacts,
    VerifiedJobInput,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_event_logging as _event_logging
import magnet_provider.provider_events as _events
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptReadUnavailable,
    ExecutionAttemptUnavailable,
    JobInputReadUnavailable,
    ProviderJobNotFound,
    ProviderProtocolClient,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)
from magnet_provider.run_generation import (
    CreatedAtWindow,
    RunGenerationIdentity,
    run_generation_fingerprint,
)


JOB_REF = "job:one"
PROVIDER_REF = "provider:one"
ANALYSIS_KIND_REF = "mol_from_1h_peaks"
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
FAILURE_CODE = "model_output_invalid"
FAILURE_MESSAGE = "Model output did not satisfy the release contract."
FAILURE_KIND = "test_failure"
RESULT_SCHEMA_ID = "test.provider.analysis_result.v1"
CREATED_AT = datetime(2026, 7, 13, 12, 0, tzinfo=UTC)
JOB_INPUT_TEXT = "private scientific input"
JOB_INPUT_BYTES = JOB_INPUT_TEXT.encode("utf-8")
INPUT_FINGERPRINT = "sha256:" + sha256(JOB_INPUT_BYTES).hexdigest()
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
            "canonical_input_base64": b64encode(JOB_INPUT_BYTES).decode("ascii"),
            "input_byte_length": len(JOB_INPUT_BYTES),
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


def _progress_response(command: PreparedAttemptProgress) -> bytes:
    return canonical_json_bytes(
        {
            "condition_code": command.condition_code,
            "execution_attempt_ref": command.execution_attempt_ref,
            "phase": command.phase.value,
            "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
            "updated_at": "2026-07-13T12:34:58Z",
        }
    )


def _attempt_read_response(
    *,
    attempt_state: str = "in_progress",
    job_state: str = "open",
) -> bytes:
    return canonical_json_bytes(
        {
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "job_ref": JOB_REF,
            "job_state": job_state,
            "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
            "state": attempt_state,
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
    return canonical_json_bytes(values | changes)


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


def _structured_event_facts(message: str) -> dict[str, object]:
    return {
        name: ast.literal_eval(value)
        for fact in message.split("; ")
        for name, value in (fact.split("=", 1),)
    }


def _generation() -> RunGenerationIdentity:
    return RunGenerationIdentity(
        provider_ref=PROVIDER_REF,
        analysis_kind_ref=ANALYSIS_KIND_REF,
        generation_id="manual-20260713",
        scope=CreatedAtWindow(
            not_before=datetime(2026, 7, 13, tzinfo=UTC),
            not_after=datetime(2026, 7, 14, tzinfo=UTC),
        ),
    )


def _authority(
    *,
    maximum_result_bytes: int = len(CANONICAL_RESULT),
    failure_policy: AnalysisFailurePolicy | None = None,
) -> RunAuthority:
    generation = _generation()
    return RunAuthority(
        generation=generation,
        result_schema_id=RESULT_SCHEMA_ID,
        maximum_result_bytes=maximum_result_bytes,
        failure_policy=(
            failure_policy
            if failure_policy is not None
            else AnalysisFailurePolicy(
                (
                    AnalysisFailureRule(
                        FAILURE_KIND,
                        ReportedFailurePublication(FAILURE_CODE),
                    ),
                )
            )
        ),
    )


def _selection(
    *,
    analysis_kind_ref: str = ANALYSIS_KIND_REF,
    created_at: datetime = CREATED_AT,
) -> SelectedJob:
    return SelectedJob(
        input_facts=AdmittedFeedInputFacts(
            job_ref=JOB_REF,
            input_schema_id=JOB_INPUT_SCHEMA_ID,
            input_fingerprint=INPUT_FINGERPRINT,
            input_byte_length=len(JOB_INPUT_BYTES),
        ),
        analysis_kind_ref=analysis_kind_ref,
        created_at=created_at,
    )


class _ProtocolScript:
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
                | ExecutionAttemptConflict
                | ProviderProtocolFailure,
                ...,
            ]
            | None
        ) = None,
        complete_outcomes: (
            tuple[
                bytes
                | ExecutionAttemptNotFound
                | ExecutionAttemptUnavailable
                | ExecutionAttemptConflict
                | ProviderProtocolFailure,
                ...,
            ]
            | None
        ) = None,
        fail_outcomes: (
            tuple[
                bytes
                | ExecutionAttemptNotFound
                | ExecutionAttemptUnavailable
                | ExecutionAttemptConflict
                | ProviderProtocolFailure,
                ...,
            ]
            | None
        ) = None,
        progress_outcomes: tuple[object, ...] | None = None,
        attempt_read_outcomes: tuple[object, ...] | None = None,
    ) -> None:
        self._calls = calls
        self._input_read_outcomes = (
            (_input_response(),)
            if input_read_outcomes is None
            else input_read_outcomes
        )
        self._start_outcomes = (
            (_start_response(),) if start_outcomes is None else start_outcomes
        )
        self._complete_outcomes = (
            (_complete_response(),)
            if complete_outcomes is None
            else complete_outcomes
        )
        self._fail_outcomes = (
            (_fail_response(),) if fail_outcomes is None else fail_outcomes
        )
        self._progress_outcomes = progress_outcomes
        self._attempt_read_outcomes = (
            (_attempt_read_response(),)
            if attempt_read_outcomes is None
            else attempt_read_outcomes
        )
        self.start_commands: list[PreparedAttemptStart] = []
        self.progress_commands: list[PreparedAttemptProgress] = []
        self.complete_commands: list[PreparedAttemptComplete] = []
        self.fail_commands: list[PreparedAttemptFail] = []
        self.attempt_reads: list[str] = []

    @property
    def start_command(self) -> PreparedAttemptStart | None:
        return self.start_commands[-1] if self.start_commands else None

    @property
    def complete_command(self) -> PreparedAttemptComplete | None:
        return self.complete_commands[-1] if self.complete_commands else None

    @property
    def fail_command(self) -> PreparedAttemptFail | None:
        return self.fail_commands[-1] if self.fail_commands else None

    async def read_job_input(
        self,
        *,
        job_ref: str,
        analysis_kind_ref: str,
    ) -> bytes | ProviderJobNotFound | JobInputReadUnavailable:
        delivery_index = self._calls.count("input.read")
        if (
            delivery_index >= len(self._input_read_outcomes)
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
        | ProviderProtocolFailure
    ):
        delivery_index = len(self.start_commands)
        if (
            delivery_index >= len(self._start_outcomes)
            or type(command) is not PreparedAttemptStart
        ):
            raise AssertionError("unexpected attempt start")
        self._calls.append("attempt.start")
        self.start_commands.append(command)
        return self._start_outcomes[delivery_index]

    async def read_execution_attempt(
        self,
        execution_attempt_ref: str,
        /,
    ) -> object:
        delivery_index = len(self.attempt_reads)
        if (
            execution_attempt_ref != EXECUTION_ATTEMPT_REF
            or delivery_index >= len(self._attempt_read_outcomes)
        ):
            raise AssertionError("unexpected attempt read")
        self.attempt_reads.append(execution_attempt_ref)
        outcome = self._attempt_read_outcomes[delivery_index]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ):
        delivery_index = len(self.fail_commands)
        if (
            delivery_index >= len(self._fail_outcomes)
            or type(command) is not PreparedAttemptFail
        ):
            raise AssertionError("unexpected attempt fail")
        self._calls.append("attempt.fail")
        self.fail_commands.append(command)
        return self._fail_outcomes[delivery_index]

    async def report_attempt_progress(
        self,
        command: PreparedAttemptProgress,
        /,
    ) -> object:
        if type(command) is not PreparedAttemptProgress:
            raise AssertionError("unexpected attempt progress")
        self._calls.append(f"attempt.progress:{command.phase.value}")
        self.progress_commands.append(command)
        if self._progress_outcomes is not None:
            outcome = self._progress_outcomes[len(self.progress_commands) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return _progress_response(command)

    async def complete_attempt(
        self,
        command: PreparedAttemptComplete,
        /,
    ) -> (
        bytes
        | ExecutionAttemptNotFound
        | ExecutionAttemptUnavailable
        | ExecutionAttemptConflict
        | ProviderProtocolFailure
    ):
        delivery_index = len(self.complete_commands)
        if (
            delivery_index >= len(self._complete_outcomes)
            or type(command) is not PreparedAttemptComplete
        ):
            raise AssertionError("unexpected attempt complete")
        self._calls.append("attempt.complete")
        self.complete_commands.append(command)
        return self._complete_outcomes[delivery_index]


class _AnalysisScript:
    def __init__(
        self,
        calls: list[str],
        outcome: AnalysisOutcome,
    ) -> None:
        self._calls = calls
        self._outcome = outcome
        self.requests: list[AnalysisRequest] = []
        self.progress_reporters: list[AttemptProgressReporter] = []
        self.analysis_kind_ref = ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        return True

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        if type(request) is not AnalysisRequest:
            raise AssertionError("unexpected analysis call")
        self._calls.append("analysis.process")
        self.requests.append(request)
        self.progress_reporters.append(progress)
        return self._outcome


class _BlockingAnalysisScript(_AnalysisScript):
    def __init__(self, calls: list[str], *, cleanup_fails: bool = False) -> None:
        super().__init__(
            calls,
            AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
        )
        self.entered = asyncio.Event()
        self.joined = asyncio.Event()
        self._cleanup_fails = cleanup_fails

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisSucceeded:
        self.entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            if self._cleanup_fails:
                raise RuntimeError("private cleanup failure") from None
            raise
        finally:
            self.joined.set()
        raise AssertionError("unreachable")


async def _decline_terminal_redelivery() -> bool:
    return False


async def _reject_unexpected_terminal_redelivery() -> bool:
    raise AssertionError("terminal redelivery was not expected")


async def _accept_observation_availability(_available: bool) -> bool:
    return True


async def _accept_analysis_availability(_available: bool) -> bool:
    return True


async def _reject_unexpected_analysis_retry() -> bool:
    raise AssertionError("analysis retry was not expected")


async def _reject_unexpected_start_retry() -> bool:
    raise AssertionError("Attempt start retry was not expected")


async def _wait_until_observation_is_cancelled() -> bool:
    await asyncio.Future()
    raise AssertionError("unreachable")


async def _run_one(
    selection: SelectedJob,
    *,
    implementation_ref: str = "e01",
    authority: RunAuthority,
    provider_client: ProviderProtocolClient,
    analysis_processor: ProviderAnalysisProcessor,
    report_attempt_observation_availability: Callable[
        [bool], Awaitable[bool]
    ] = _accept_observation_availability,
    wait_before_attempt_observation: Callable[
        [], Awaitable[bool]
    ] = _wait_until_observation_is_cancelled,
    report_analysis_availability: Callable[
        [bool], Awaitable[bool]
    ] = _accept_analysis_availability,
    wait_before_analysis_retry: Callable[
        [], Awaitable[bool]
    ] = _reject_unexpected_analysis_retry,
    wait_before_start_retry: Callable[
        [], Awaitable[bool]
    ] = _reject_unexpected_start_retry,
    maximum_cancellation_observation_gap_seconds: float = 45,
    event_logging: ProviderEventLogging | None = None,
    wait_before_terminal_redelivery: Callable[
        [], Awaitable[bool]
    ] = _reject_unexpected_terminal_redelivery,
) -> object:
    event_logging = (
        ProviderEventLogging.load()
        if event_logging is None
        else event_logging
    )
    return await run_one(
        selection,
        event_logging=event_logging,
        implementation_ref=implementation_ref,
        authority=authority,
        provider_client=provider_client,
        analysis_processor=analysis_processor,
        report_attempt_observation_availability=(
            report_attempt_observation_availability
        ),
        wait_before_attempt_observation=wait_before_attempt_observation,
        report_analysis_availability=report_analysis_availability,
        wait_before_analysis_retry=wait_before_analysis_retry,
        wait_before_start_retry=wait_before_start_retry,
        maximum_cancellation_observation_gap_seconds=(
            maximum_cancellation_observation_gap_seconds
        ),
        wait_before_terminal_redelivery=wait_before_terminal_redelivery,
    )


class RunOneAdmissionTests(unittest.IsolatedAsyncioTestCase):
    """Prove reversible gates and authoritative Attempt admission."""

    async def test_processor_readiness_gates_attempt_admission(self) -> None:
        for readiness in (False, RuntimeError("private readiness diagnostic")):
            with self.subTest(readiness=type(readiness).__name__):
                calls: list[str] = []
                client = _ProtocolScript(calls)

                class ReadinessProcessor(_AnalysisScript):
                    async def ensure_ready(self) -> bool:
                        calls.append("analysis.ensure_ready")
                        if isinstance(readiness, Exception):
                            raise readiness
                        return readiness

                operation = _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=ReadinessProcessor(
                        calls,
                        AnalysisIndeterminate(),
                    ),
                )
                if readiness is False:
                    outcome = await operation
                    self.assertIs(type(outcome), AnalysisProcessorUnavailable)
                else:
                    with self.assertRaises(FatalRunError) as raised:
                        await operation
                    self.assertEqual(
                        raised.exception.reason,
                        "analysis_processor_readiness_exception",
                    )
                    self.assertIsNone(raised.exception.__context__)
                    self.assertNotIn("private", str(raised.exception))

                self.assertEqual(calls, ["input.read", "analysis.ensure_ready"])
                self.assertIsNone(client.start_command)

    async def test_proven_undelivered_start_returns_to_admission(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
            ),
        )
        processor = _AnalysisScript(calls, AnalysisIndeterminate())

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(result), StartNotDelivered)
        self.assertEqual(calls, ["input.read", "attempt.start"])
        self.assertEqual(processor.requests, [])

    async def test_uncertain_start_replays_exact_command_inside_campaign(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                _start_response(replayed=True),
            ),
        )
        processor = _AnalysisScript(
            calls,
            ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
        )
        wait_before_start_retry = AsyncMock(return_value=True)

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
            wait_before_start_retry=wait_before_start_retry,
        )

        self.assertIs(type(result), AttemptFailReceipt)
        self.assertIs(client.start_commands[0], client.start_commands[1])
        self.assertEqual(calls[:3], ["input.read", "attempt.start", "attempt.start"])
        self.assertEqual(len(processor.requests), 1)

    async def test_uncertain_start_replayed_terminal_does_not_run_analysis(
        self,
    ) -> None:
        for state, disposition in (
            ("succeeded", StartDisposition.REPLAYED_SUCCEEDED),
            ("failed", StartDisposition.REPLAYED_FAILED),
            ("expired", StartDisposition.REPLAYED_EXPIRED),
        ):
            with self.subTest(state=state):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(
                        ExecutionAttemptUnavailable(
                            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                        ),
                        _start_response(state=state, replayed=True),
                    ),
                )
                processor = _AnalysisScript(calls, AnalysisIndeterminate())

                result = await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=processor,
                    wait_before_start_retry=AsyncMock(return_value=True),
                )

                self.assertIs(type(result), ExistingTerminal)
                self.assertIs(result.start_receipt.disposition, disposition)
                self.assertIs(client.start_commands[0], client.start_commands[1])
                self.assertEqual(calls, ["input.read", "attempt.start", "attempt.start"])
                self.assertEqual(processor.requests, [])

    async def test_uncertain_start_conflict_is_not_replay_success(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                ExecutionAttemptConflict(),
            ),
        )
        processor = _AnalysisScript(calls, AnalysisIndeterminate())

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
            wait_before_start_retry=AsyncMock(return_value=True),
        )

        self.assertIs(type(result), StartConflict)
        self.assertIs(client.start_commands[0], client.start_commands[1])
        self.assertEqual(processor.requests, [])

    async def test_uncertain_start_not_found_remains_unresolved(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                ProviderJobNotFound(),
            ),
        )

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=_AnalysisScript(calls, AnalysisIndeterminate()),
            wait_before_start_retry=AsyncMock(return_value=True),
        )

        self.assertIs(type(result), StartReconciliationNeeded)
        self.assertIs(client.start_commands[0], client.start_commands[1])

    async def test_uncertain_start_keeps_replaying_after_proven_noncommit(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
                _start_response(replayed=True),
            ),
        )
        wait_before_start_retry = AsyncMock(return_value=True)

        await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=_AnalysisScript(calls, AnalysisIndeterminate()),
            wait_before_start_retry=wait_before_start_retry,
        )

        self.assertEqual(len(client.start_commands), 3)
        self.assertTrue(
            all(command is client.start_commands[0] for command in client.start_commands)
        )

    async def test_authoritative_start_outcomes_close_without_analysis(self) -> None:
        cases = (
            ProviderJobNotFound(),
            ExecutionAttemptConflict(),
        )
        for start_outcome in cases:
            with self.subTest(outcome_type=type(start_outcome).__name__):
                calls: list[str] = []
                client = _ProtocolScript(calls, start_outcomes=(start_outcome,))
                processor = _AnalysisScript(calls, AnalysisIndeterminate())

                result = await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=processor,
                )

                if type(start_outcome) is ExecutionAttemptConflict:
                    self.assertIs(type(result), StartConflict)
                    self.assertEqual(
                        result.provider_attempt_key,
                        client.start_command.provider_attempt_key,
                    )
                else:
                    self.assertEqual(result, StaleSelection())
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_missing_provider_job_closes_as_stale_at_input_read(self) -> None:
        calls: list[str] = []
        client_outcome = ProviderJobNotFound()
        client = _ProtocolScript(calls, input_read_outcomes=(client_outcome,))
        processor = _AnalysisScript(calls, AnalysisIndeterminate())

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(result, StaleSelection())
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_input_read_unavailability_returns_retryable_marker(self) -> None:
        calls: list[str] = []
        client_outcome = JobInputReadUnavailable()
        client = _ProtocolScript(calls, input_read_outcomes=(client_outcome,))
        processor = _AnalysisScript(calls, AnalysisIndeterminate())
        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(result), InputReadUnavailable)
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_processor_kind_is_checked_before_provider_io(self) -> None:
        for processor_kind, reason in (
            (object(), "processor_analysis_kind_ref"),
            ("other_analysis", "processor_analysis_kind_mismatch"),
        ):
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _ProtocolScript(calls)
                processor = _AnalysisScript(calls, AnalysisIndeterminate())
                processor.analysis_kind_ref = processor_kind

                with self.assertRaises(FatalRunError) as caught:
                    await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                    )

                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(calls, [])
                self.assertIsNone(client.start_command)

    async def test_out_of_scope_selection_is_rejected_before_effects(self) -> None:
        selections = (
            _selection(analysis_kind_ref="other_analysis"),
            _selection(created_at=datetime(2026, 7, 12, tzinfo=UTC)),
        )
        for selection in selections:
            calls: list[str] = []
            processor = _AnalysisScript(calls, AnalysisIndeterminate())
            processor.ensure_ready = AsyncMock(
                side_effect=AssertionError("unexpected processor use")
            )
            result = await _run_one(
                selection,
                authority=_authority(),
                provider_client=_ProtocolScript(calls),
                analysis_processor=processor,
            )
            self.assertIs(type(result), SelectionNotAdmitted)
            self.assertEqual(calls, [])
            self.assertEqual(processor.requests, [])

    async def test_fresh_campaign_replay_never_opens_analysis(self) -> None:
        cases = (
            ("in_progress", ExistingInProgress, StartDisposition.REPLAYED_IN_PROGRESS),
            ("succeeded", ExistingTerminal, StartDisposition.REPLAYED_SUCCEEDED),
            ("failed", ExistingTerminal, StartDisposition.REPLAYED_FAILED),
            ("expired", ExistingTerminal, StartDisposition.REPLAYED_EXPIRED),
        )
        for state, result_type, disposition in cases:
            with self.subTest(state=state):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(_start_response(state=state, replayed=True),),
                )
                processor = _AnalysisScript(
                    calls,
                    ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                )

                with self.assertNoLogs(
                    "magnet_provider.provider_event_logging",
                    level="INFO",
                ):
                    result = await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                    )

                self.assertIs(type(result), result_type)
                self.assertEqual(result.start_receipt.disposition, disposition)
                self.assertEqual(
                    result.start_receipt.provider_attempt_key,
                    client.start_command.provider_attempt_key,
                )
                self.assertEqual(
                    result.start_receipt.execution_attempt_ref,
                    EXECUTION_ATTEMPT_REF,
                )
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.fail_command)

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
            (
                _start_response(state="succeeded"),
                "drifting_start_response:fresh_terminal_state",
                DriftingStartResponseEvidence,
            ),
            (
                _start_response(state="failed"),
                "drifting_start_response:fresh_terminal_state",
                DriftingStartResponseEvidence,
            ),
        )
        for start_response, reason, evidence_type in cases:
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(start_response,),
                )
                processor = _AnalysisScript(
                    calls,
                    ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                )

                try:
                    await _run_one(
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
                self.assertEqual(evidence.reason, reason.split(":", 1)[1])
                self.assertEqual(
                    evidence.provider_attempt_key,
                    client.start_command.provider_attempt_key,
                )
                self.assertFalse(hasattr(evidence, "response"))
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
                            self.assertIsNot(type(retained), VerifiedJobInput)
                            if type(retained) is bytes:
                                self.assertNotIn(b"private", retained)
                            if type(retained) is str:
                                self.assertNotIn("private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start"],
                )
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)


class RunOneCoordinationTests(unittest.IsolatedAsyncioTestCase):
    """Prove execution, observation, cancellation, and campaign coordination."""

    async def test_cancellation_stops_and_joins_analysis_without_terminal(
        self,
    ) -> None:
        calls: list[str] = []
        processor = _BlockingAnalysisScript(calls)
        availability: list[bool] = []

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        async def observe_now() -> bool:
            await processor.entered.wait()
            return True

        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                ExecutionAttemptReadUnavailable(),
                _attempt_read_response(job_state="cancelled"),
            ),
        )
        outcome = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
            report_attempt_observation_availability=report,
            wait_before_attempt_observation=observe_now,
        )

        self.assertEqual(
            outcome,
            JobCancelled(
                provider_attempt_key=client.start_command.provider_attempt_key,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
        self.assertTrue(processor.joined.is_set())
        self.assertEqual(availability, [False])
        self.assertEqual(len(client.attempt_reads), 3)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_expiry_stops_and_joins_analysis_without_terminal(self) -> None:
        calls: list[str] = []
        processor = _BlockingAnalysisScript(calls)

        async def observe_now() -> bool:
            await processor.entered.wait()
            return True

        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                _attempt_read_response(attempt_state="expired"),
            ),
        )
        outcome = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
            wait_before_attempt_observation=observe_now,
        )

        self.assertIs(type(outcome), AttemptExpired)
        self.assertTrue(processor.joined.is_set())
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_controller_cancellation_joins_analysis_and_observer(
        self,
    ) -> None:
        calls: list[str] = []
        observation_entered = asyncio.Event()
        observation_joined = asyncio.Event()
        processor = _BlockingAnalysisScript(calls)

        async def wait() -> bool:
            observation_entered.set()
            try:
                await asyncio.Future()
            finally:
                observation_joined.set()
            raise AssertionError("unreachable")

        operation = asyncio.create_task(
            _run_one(
                _selection(),
                authority=_authority(),
                provider_client=_ProtocolScript(calls),
                analysis_processor=processor,
                wait_before_attempt_observation=wait,
            )
        )
        await processor.entered.wait()
        await observation_entered.wait()
        operation.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await operation
        self.assertTrue(processor.joined.is_set())
        self.assertTrue(observation_joined.is_set())

    async def test_cancellation_before_analysis_never_enters_processor(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(job_state="cancelled"),
            ),
        )
        processor = _AnalysisScript(
            calls,
            AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
        )

        outcome = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(outcome), JobCancelled)
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_expiry_before_analysis_never_enters_processor(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(attempt_state="expired"),
            ),
        )
        processor = _AnalysisScript(
            calls,
            AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
        )

        outcome = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(
            outcome,
            AttemptExpired(
                provider_attempt_key=client.start_command.provider_attempt_key,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_attempt_observation_failure_holds_the_started_attempt(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(attempt_state="succeeded"),
            ),
        )

        with (
            self.assertLogs("magnet_provider", level="WARNING") as logs,
            self.assertRaises(FatalRunError) as raised,
        ):
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=_AnalysisScript(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                ),
            )

        self.assertEqual(
            raised.exception.reason,
            "attempt_observation_failed:attempt_succeeded_job_open",
        )
        self.assertIs(
            raised.exception.reconciliation.reason,
            AnalysisReconciliationReason.ATTEMPT_OBSERVATION_FAILED,
        )
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(
            _structured_event_facts(logs.records[0].getMessage()),
            {
                "provider_event": "attempt_observation_failed",
                "provider_attempt_key": client.start_commands[
                    0
                ].provider_attempt_key,
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "exc.reason": "attempt_succeeded_job_open",
            },
        )

    async def test_observation_loss_is_bounded_and_joins_analysis(self) -> None:
        calls: list[str] = []
        availability: list[bool] = []
        waits = 0
        processor = _BlockingAnalysisScript(calls)

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        async def wait() -> bool:
            nonlocal waits
            waits += 1
            if waits > 1:
                await asyncio.sleep(0.02)
            return True

        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                ExecutionAttemptReadUnavailable(),
            ),
        )
        with self.assertLogs("magnet_provider", level="WARNING") as logs:
            outcome = await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                report_attempt_observation_availability=report,
                wait_before_attempt_observation=wait,
                maximum_cancellation_observation_gap_seconds=0.01,
            )

        self.assertIs(type(outcome), AttemptObservationGapExpired)
        self.assertEqual(availability, [False])
        self.assertTrue(processor.joined.is_set())
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)
        self.assertEqual(
            _structured_event_facts(logs.records[0].getMessage()),
            {
                "provider_event": "attempt_observation_failed",
                "provider_attempt_key": client.start_commands[
                    0
                ].provider_attempt_key,
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "exc.reason": "unavailable_too_long",
            },
        )

    async def test_unavailable_analysis_retries_inside_one_started_attempt(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(_attempt_read_response(),),
        )
        outcomes = iter(
            (
                AnalysisUnavailable("interpreter_unavailable"),
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
            )
        )

        class RecoveringProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisOutcome:
                self._calls.append("analysis.process")
                self.requests.append(request)
                self.progress_reporters.append(progress)
                await progress.report(AttemptProgressPhase.PREPARING)
                return next(outcomes)

        async def retry() -> bool:
            calls.append("analysis.retry_wait")
            return True

        processor = RecoveringProcessor(calls, AnalysisIndeterminate())
        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
            wait_before_analysis_retry=retry,
        )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(calls.count("attempt.start"), 1)
        self.assertEqual(calls.count("analysis.process"), 2)
        self.assertEqual(calls.count("attempt.complete"), 1)
        self.assertEqual(client.fail_commands, [])
        self.assertEqual(len(client.progress_commands), 3)

    async def test_unavailability_before_preparing_requires_reconciliation(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        retries = 0

        async def retry() -> bool:
            nonlocal retries
            retries += 1
            return True

        with self.assertRaises(FatalRunError) as raised:
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=_AnalysisScript(
                    calls,
                    AnalysisUnavailable("interpreter_unavailable"),
                ),
                wait_before_analysis_retry=retry,
            )

        self.assertEqual(raised.exception.reason, "progress_reporting_failure")
        self.assertIsInstance(
            raised.exception.reconciliation,
            AnalysisReconciliationNeeded,
        )
        self.assertEqual(client.progress_commands, [])
        self.assertEqual(retries, 0)

    async def test_retry_cancellation_survives_cancelled_event_destination(self) -> None:
        calls: list[str] = []
        retry_entered = asyncio.Event()
        retry_joined = asyncio.Event()
        destination_calls = 0

        def failing_destination(_message: str) -> None:
            nonlocal destination_calls
            destination_calls += 1
            raise RuntimeError("private cancellation destination")

        event_logging = ProviderEventLogging(
            _destinations={
                event_type: (
                    failing_destination
                    if event_type is _events.AnalysisRetryCancelled
                    else (lambda _message: None)
                )
                for event_type in _event_logging._DEFAULT_EVENT_LEVELS
            }
        )
        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                _attempt_read_response(job_state="cancelled"),
            ),
        )

        async def retry() -> bool:
            retry_entered.set()
            try:
                await asyncio.Future()
            finally:
                retry_joined.set()
            return True

        async def observe() -> bool:
            await retry_entered.wait()
            return True

        processor = _AnalysisScript(
            calls,
            AnalysisUnavailable("interpreter_unavailable"),
        )

        async def process(
            request: AnalysisRequest,
            /,
            *,
            progress: AttemptProgressReporter,
        ) -> AnalysisUnavailable:
            processor.requests.append(request)
            processor.progress_reporters.append(progress)
            calls.append("analysis.process")
            await progress.report(AttemptProgressPhase.PREPARING)
            return AnalysisUnavailable("interpreter_unavailable")

        processor.process = process  # type: ignore[method-assign]
        result = await asyncio.wait_for(
            _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                event_logging=event_logging,
                wait_before_attempt_observation=observe,
                wait_before_analysis_retry=retry,
            ),
            timeout=5,
        )

        self.assertIs(type(result), JobCancelled)
        self.assertEqual(destination_calls, 1)
        self.assertTrue(retry_joined.is_set())
        self.assertEqual(calls.count("analysis.process"), 1)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_terminal_conflict_requires_confirmed_expiry(self) -> None:
        confirmations = (
            _attempt_read_response(),
            _attempt_read_response(job_state="cancelled"),
            _attempt_read_response(attempt_state="succeeded"),
            _attempt_read_response(attempt_state="failed"),
        )
        for confirmation in confirmations:
            with self.subTest(confirmation=confirmation):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    complete_outcomes=(ExecutionAttemptConflict(),),
                    attempt_read_outcomes=(
                        _attempt_read_response(),
                        confirmation,
                    ),
                )

                result = await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=_AnalysisScript(
                        calls,
                        AnalysisSucceeded(
                            RESULT_SCHEMA_ID,
                            CANONICAL_RESULT,
                        ),
                    ),
                )

                self.assertIs(type(result), CompleteReconciliationNeeded)
                self.assertIs(
                    result.reason,
                    TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
                )
                self.assertIsNotNone(client.complete_command)
                self.assertEqual(len(client.attempt_reads), 2)

    async def test_terminal_conflict_confirmed_expired_discards_local_outcome(
        self,
    ) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                {"complete_outcomes": (ExecutionAttemptConflict(),)},
            ),
            (
                ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                {"fail_outcomes": (ExecutionAttemptConflict(),)},
            ),
        )
        for analysis_outcome, terminal_outcomes in cases:
            with self.subTest(outcome_type=type(analysis_outcome).__name__):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    attempt_read_outcomes=(
                        _attempt_read_response(),
                        _attempt_read_response(attempt_state="expired"),
                    ),
                    **terminal_outcomes,
                )

                result = await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=_AnalysisScript(calls, analysis_outcome),
                )

                self.assertIs(type(result), AttemptExpired)
                self.assertEqual(len(client.attempt_reads), 2)

    async def test_terminal_conflict_waits_through_read_outage_for_expiry(
        self,
    ) -> None:
        calls: list[str] = []
        availability: list[bool] = []

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        client = _ProtocolScript(
            calls,
            complete_outcomes=(ExecutionAttemptConflict(),),
            attempt_read_outcomes=(
                _attempt_read_response(),
                ExecutionAttemptReadUnavailable(),
                _attempt_read_response(attempt_state="expired"),
            ),
        )

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=_AnalysisScript(
                calls,
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
            ),
            report_attempt_observation_availability=report,
            wait_before_attempt_observation=AsyncMock(return_value=True),
        )

        self.assertIs(type(result), AttemptExpired)
        self.assertEqual(availability, [False])
        self.assertEqual(len(client.attempt_reads), 3)

    async def test_untrusted_terminal_conflict_confirmation_is_not_expiry(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            complete_outcomes=(ExecutionAttemptConflict(),),
            attempt_read_outcomes=(
                _attempt_read_response(),
                canonical_json_bytes({"not": "an Attempt snapshot"}),
            ),
        )

        with self.assertLogs("magnet_provider", logging.WARNING):
            result = await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=_AnalysisScript(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                ),
            )

        self.assertIs(type(result), CompleteReconciliationNeeded)
        self.assertIs(
            result.reason,
            TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
        )

    async def test_terminal_conflict_confirmation_propagates_cancellation(
        self,
    ) -> None:
        calls: list[str] = []
        waits = 0

        async def cancel_wait() -> bool:
            nonlocal waits
            waits += 1
            if waits == 1:
                await asyncio.Future()
            raise asyncio.CancelledError

        client = _ProtocolScript(
            calls,
            complete_outcomes=(ExecutionAttemptConflict(),),
            attempt_read_outcomes=(
                _attempt_read_response(),
                ExecutionAttemptReadUnavailable(),
            ),
        )

        with self.assertRaises(asyncio.CancelledError):
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=_AnalysisScript(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                ),
                wait_before_attempt_observation=cancel_wait,
            )

    async def test_transient_terminal_unavailability_redelivers_exact_intent(
        self,
    ) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                "complete",
                _complete_response(replayed=True),
                AttemptCompleteReceipt,
            ),
            (
                ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                "fail",
                _fail_response(replayed=True),
                AttemptFailReceipt,
            ),
        )
        for analysis_outcome, stage, replay_response, receipt_type in cases:
            for certainty in ExecutionAttemptCommitCertainty:
                with self.subTest(stage=stage, certainty=certainty.value):
                    calls: list[str] = []
                    unavailable = ExecutionAttemptUnavailable(certainty)
                    client = _ProtocolScript(
                        calls,
                        complete_outcomes=(unavailable, replay_response),
                        fail_outcomes=(unavailable, replay_response),
                    )
                    waits = 0

                    async def wait_before_redelivery() -> bool:
                        nonlocal waits
                        waits += 1
                        return True

                    result = await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=_AnalysisScript(
                            calls,
                            analysis_outcome,
                        ),
                        wait_before_terminal_redelivery=wait_before_redelivery,
                    )

                    commands = (
                        client.complete_commands
                        if stage == "complete"
                        else client.fail_commands
                    )
                    self.assertIs(type(result), receipt_type)
                    self.assertTrue(result.replayed)
                    self.assertEqual(waits, 1)
                    self.assertEqual(len(commands), 2)
                    self.assertIs(commands[0], commands[1])
                    self.assertEqual(calls.count("analysis.process"), 1)
                    self.assertEqual(calls.count(f"attempt.{stage}"), 2)

    async def test_unavailability_cannot_escape_the_retry_boundary(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)

        with patch(
            "magnet_provider.controller._race_analysis_with_attempt_observation",
            new=AsyncMock(
                return_value=AnalysisUnavailable("interpreter_unavailable")
            ),
        ):
            with self.assertLogs("magnet_provider", logging.ERROR) as logs:
                with self.assertRaises(FatalRunError) as caught:
                    await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=_AnalysisScript(
                            calls,
                            AnalysisIndeterminate(),
                        ),
                    )

        self.assertEqual(
            caught.exception.reason,
            "analysis_unavailability_escaped_retry_boundary",
        )
        self.assertIs(
            caught.exception.reconciliation.reason,
            AnalysisReconciliationReason.UNAVAILABILITY_ESCAPED_RETRY_BOUNDARY,
        )
        self.assertEqual(logs.records[-1].levelname, "ERROR")
        self.assertEqual(
            _structured_event_facts(logs.records[-1].getMessage()),
            {
                "provider_event": "analysis_retry_boundary_violation",
                "provider_attempt_key": client.start_commands[
                    0
                ].provider_attempt_key,
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "outcome.kind": "interpreter_unavailable",
                "implementation_ref": "e01",
                "analysis_kind_ref": ANALYSIS_KIND_REF,
            },
        )
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_fresh_attempt_binds_progress_to_its_server_identity(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)

        class ProgressingProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisSucceeded:
                calls.append("analysis.process")
                await progress.report(AttemptProgressPhase.PREPARING)
                await progress.report(AttemptProgressPhase.RUNNING)
                return AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)

        with self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=ProgressingProcessor(
                    calls,
                    AnalysisIndeterminate(),
                ),
            )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(
            calls,
            [
                "input.read",
                "attempt.start",
                "analysis.process",
                "attempt.progress:preparing",
                "attempt.progress:running",
                "attempt.complete",
            ],
        )
        self.assertEqual(
            [command.execution_attempt_ref for command in client.progress_commands],
            [EXECUTION_ATTEMPT_REF, EXECUTION_ATTEMPT_REF],
        )
        self.assertEqual(
            [command.condition_code for command in client.progress_commands],
            [None, None],
        )
        messages = [record.getMessage() for record in logs.records]
        expected_attempt_key = client.start_commands[0].provider_attempt_key
        event_facts = [_structured_event_facts(message) for message in messages]
        self.assertEqual(
            [facts["provider_event"] for facts in event_facts],
            [
                "attempt_started",
                "progress_confirmed",
                "progress_confirmed",
                "attempt_completed",
            ],
        )
        self.assertEqual(
            event_facts[0]["provider_attempt_key"], expected_attempt_key
        )
        self.assertEqual(
            event_facts[0]["execution_attempt_ref"], EXECUTION_ATTEMPT_REF
        )
        for facts in event_facts[1:3]:
            self.assertEqual(
                facts["self.provider_attempt_key"], expected_attempt_key
            )
            self.assertEqual(
                facts["self.execution_attempt_ref"], EXECUTION_ATTEMPT_REF
            )
        for message in messages:
            self.assertNotIn("private", message)
            self.assertNotIn("opaque generic result", message)
        self.assertEqual(event_facts[0]["feed.job_ref"], JOB_REF)
        self.assertEqual(
            event_facts[-1]["provider_attempt_key"], expected_attempt_key
        )
        self.assertEqual(
            event_facts[-1]["receipt.execution_attempt_ref"],
            EXECUTION_ATTEMPT_REF,
        )
        self.assertIs(event_facts[-1]["receipt.replayed"], False)


class RunOneAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    """Prove scientific outcome authorization and terminal-command choice."""

    async def test_indeterminate_analysis_holds_without_terminal_submission(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        outcome = AnalysisIndeterminate()
        processor = _AnalysisScript(calls, outcome)

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertIs(
            result.reason,
            AnalysisReconciliationReason.INDETERMINATE,
        )
        self.assertEqual(
            result.provider_attempt_key,
            client.start_command.provider_attempt_key,
        )
        self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process"],
        )
        self.assertEqual(len(processor.requests), 1)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_fresh_attempt_forwards_policy_authorized_message(
        self,
    ) -> None:
        authority = _authority()
        generation_fingerprint = run_generation_fingerprint(authority.generation)
        calls: list[str] = []
        processor_outcome = ClassifiedAnalysisFailure(
            FAILURE_KIND,
            "Ambiguous интеграл; provide 核磁共鳴 evidence 🧪.",
        )
        client = _ProtocolScript(
            calls,
            fail_outcomes=(
                _fail_response(
                    failure_message=processor_outcome.reported_message,
                ),
            ),
        )
        processor = _AnalysisScript(calls, processor_outcome)

        with self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_one(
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
            client.start_command.canonical_body,
            canonical_json_bytes(
                {
                    "job_ref": JOB_REF,
                    "provider_attempt_key": expected_attempt_key,
                    "schema_id": ATTEMPT_START_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertEqual(
            client.start_command.provider_ref,
            PROVIDER_REF,
        )
        self.assertEqual(len(processor.requests), 1)
        request = processor.requests[0]
        self.assertEqual(request.provider_attempt_key, expected_attempt_key)
        self.assertEqual(request.job_input.specification_text, JOB_INPUT_TEXT)
        self.assertIsNotNone(client.fail_command)
        self.assertEqual(
            client.fail_command.canonical_body,
            canonical_json_bytes(
                {
                    "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                    "failure_code": FAILURE_CODE,
                    "failure_message": processor_outcome.reported_message,
                    "schema_id": ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertIs(type(result), AttemptFailReceipt)
        self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(
            result.committed_at,
            datetime(2026, 7, 13, 12, 35, tzinfo=UTC),
        )
        self.assertFalse(result.replayed)
        messages = [record.getMessage() for record in logs.records]
        self.assertEqual(len(messages), 2)
        self.assertEqual(
            _structured_event_facts(messages[0]),
            {
                "provider_event": "attempt_started",
                "feed.job_ref": JOB_REF,
                "provider_attempt_key": expected_attempt_key,
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "started_at": "2026-07-13T12:34:56.123456Z",
            },
        )
        self.assertEqual(
            _structured_event_facts(messages[1]),
            {
                "provider_event": "attempt_failed",
                "provider_attempt_key": expected_attempt_key,
                "receipt.execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "command.failure_code": FAILURE_CODE,
                "committed_at": "2026-07-13T12:35:00Z",
                "receipt.replayed": False,
            },
        )
        for message in messages:
            self.assertNotIn(processor_outcome.reported_message, message)
        self.assertFalse(hasattr(result, "failure_code"))
        self.assertFalse(hasattr(result, "failure_message"))

    async def test_local_failure_policy_holds_without_terminal_submission(
        self,
    ) -> None:
        policy = AnalysisFailurePolicy(
            (AnalysisFailureRule(FAILURE_KIND, None),)
        )
        calls: list[str] = []
        client = _ProtocolScript(calls)

        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            result = await _run_one(
                _selection(),
                authority=_authority(failure_policy=policy),
                provider_client=client,
                analysis_processor=_AnalysisScript(
                    calls,
                    ClassifiedAnalysisFailure(
                        FAILURE_KIND,
                        "private operational detail",
                    ),
                ),
            )

        self.assertEqual(
            result.reason,
            AnalysisReconciliationReason.FAILURE_HELD,
        )
        self.assertIsNone(client.fail_command)
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(
            _structured_event_facts(logs.records[0].getMessage()),
            {
                "provider_event": "analysis_failure_held",
                "provider_attempt_key": client.start_commands[
                    0
                ].provider_attempt_key,
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "failure_kind": FAILURE_KIND,
            },
        )
        self.assertNotIn("private operational detail", logs.output[0])

    async def test_fresh_attempt_submits_one_exact_authorized_success(self) -> None:
        authority = _authority()
        generation_fingerprint = run_generation_fingerprint(authority.generation)
        calls: list[str] = []
        client = _ProtocolScript(calls)
        # Policy and processor output are independent values; the controller
        # binds them by exact schema and byte ceiling, not shared fixture state.
        processor_outcome = AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)
        processor = _AnalysisScript(calls, processor_outcome)
        result = await _run_one(
            _selection(),
            authority=authority,
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(
            calls,
            [
                "input.read",
                "attempt.start",
                "analysis.process",
                "attempt.complete",
            ],
        )
        self.assertEqual(
            client.start_command.provider_attempt_key,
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
            client.complete_command.canonical_body,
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
        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(result.analysis_result_ref, ANALYSIS_RESULT_REF)
        self.assertEqual(
            result.committed_at,
            datetime(2026, 7, 13, 12, 35, tzinfo=UTC),
        )
        self.assertFalse(result.replayed)
        for forbidden in (
            "canonical_result",
            "result_schema_id",
            "result_fingerprint",
            "result_byte_length",
        ):
            self.assertFalse(hasattr(result, forbidden))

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
                client = _ProtocolScript(calls)
                processor = _AnalysisScript(calls, outcome)

                with self.assertRaises(FatalRunError) as caught:
                    await _run_one(
                        _selection(),
                        authority=authority,
                        provider_client=client,
                        analysis_processor=processor,
                    )

                self.assertEqual(caught.exception.reason, reason)
                self.assertIs(
                    type(caught.exception.reconciliation),
                    AnalysisReconciliationNeeded,
                )
                self.assertIs(
                    caught.exception.reconciliation.reason,
                    AnalysisReconciliationReason(reason),
                )
                self.assertEqual(
                    calls,
                    ["input.read", "attempt.start", "analysis.process"],
                )
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_unknown_failure_kind_stops_without_terminal_submission(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        processor = _AnalysisScript(
            calls,
            ClassifiedAnalysisFailure(
                "unknown_failure",
                "private rejected interpretation",
            ),
        )

        try:
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
            )
        except FatalRunError as error:
            caught = error
        else:
            self.fail("unapproved failure did not stop run_one")

        self.assertEqual(
            caught.reason,
            "analysis_failure_policy_drift",
        )
        self.assertIs(
            type(caught.reconciliation),
            AnalysisReconciliationNeeded,
        )
        self.assertIs(
            caught.reconciliation.reason,
            AnalysisReconciliationReason.FAILURE_POLICY_DRIFT,
        )
        self.assertEqual(
            caught.reconciliation.execution_attempt_ref,
            EXECUTION_ATTEMPT_REF,
        )
        self.assertEqual(calls, ["input.read", "attempt.start", "analysis.process"])
        self.assertIsNone(client.fail_command)
        self.assertIsNone(caught.__cause__)
        self.assertNotIn("private", str(caught))
        traceback = caught.__traceback__
        found_run_one = False
        while traceback is not None:
            if traceback.tb_frame.f_code.co_name == "run_one":
                found_run_one = True
                retained_locals = traceback.tb_frame.f_locals
                for name in ("outcome", "failure_code", "failure_message"):
                    self.assertNotIn(name, retained_locals)
                for retained in retained_locals.values():
                    self.assertIsNot(type(retained), AnalysisFailed)
                    self.assertIsNot(type(retained), ClassifiedAnalysisFailure)
                    if type(retained) is str:
                        self.assertNotIn("private", retained)
            traceback = traceback.tb_next
        self.assertTrue(found_run_one)

    async def test_forwarding_rule_without_reported_message_holds_attempt(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)

        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            with self.assertRaises(FatalRunError) as raised:
                await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=_AnalysisScript(
                        calls,
                        ClassifiedAnalysisFailure(FAILURE_KIND),
                    ),
                )

        self.assertEqual(
            raised.exception.reason,
            AnalysisReconciliationReason.FAILURE_POLICY_DRIFT.value,
        )
        self.assertIsNone(client.fail_command)
        self.assertIsNotNone(client.start_command)
        assert client.start_command is not None
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(
            _structured_event_facts(logs.records[0].getMessage()),
            {
                "provider_event": "analysis_failure_policy_drift",
                "provider_attempt_key": client.start_command.provider_attempt_key,
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "failure_kind": FAILURE_KIND,
                "error.reason": "analysis_failure_message_missing",
            },
        )


class RunOneBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """Prove the public controller boundary retains only reviewed evidence."""

    async def test_cancellation_during_failure_cleanup_precedes_analysis_failure(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        observer_joined = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()

        class FailingProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisOutcome:
                raise RuntimeError("private processor failure")

        async def observe_until_cancelled() -> bool:
            try:
                await asyncio.Future()
            finally:
                observer_joined.set()
            raise AssertionError("observer resumed after cancellation")

        real_join = _controller._join_after_cancel

        async def join_after_primary_failure(
            task: asyncio.Task[object],
            *,
            cancellation_requested: bool,
        ) -> tuple[bool, bool]:
            cleanup_started.set()
            owner_cancelled = False
            try:
                await release_cleanup.wait()
            except asyncio.CancelledError:
                owner_cancelled = True
                await release_cleanup.wait()
            failed, joined_owner_cancelled = await real_join(
                task,
                cancellation_requested=cancellation_requested,
            )
            return failed, owner_cancelled or joined_owner_cancelled

        with patch.object(
            _controller,
            "_join_after_cancel",
            side_effect=join_after_primary_failure,
        ):
            operation = asyncio.create_task(
                _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=FailingProcessor(
                        calls,
                        AnalysisIndeterminate(),
                    ),
                    wait_before_attempt_observation=observe_until_cancelled,
                )
            )
            await cleanup_started.wait()

            operation.cancel()
            await asyncio.sleep(0)
            release_cleanup.set()
            with self.assertRaises(asyncio.CancelledError):
                await operation

        self.assertTrue(observer_joined.is_set())
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_handled_earlier_cancellation_does_not_cancel_analysis_join(
        self,
    ) -> None:
        calls: list[str] = []
        processor = _BlockingAnalysisScript(calls)

        async def observe_now() -> bool:
            await processor.entered.wait()
            return True

        owner = asyncio.current_task()
        assert owner is not None
        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.sleep(0)
        try:
            result = await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=_ProtocolScript(
                    calls,
                    attempt_read_outcomes=(
                        _attempt_read_response(),
                        _attempt_read_response(job_state="cancelled"),
                    ),
                ),
                analysis_processor=processor,
                wait_before_attempt_observation=observe_now,
            )
        finally:
            owner.uncancel()

        self.assertIs(type(result), JobCancelled)

    async def test_cancellation_cleanup_failure_holds_attempt(self) -> None:
        calls: list[str] = []
        processor = _BlockingAnalysisScript(calls, cleanup_fails=True)

        async def observe_now() -> bool:
            await processor.entered.wait()
            return True

        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                _attempt_read_response(job_state="cancelled"),
            ),
        )
        with (
            self.assertLogs("magnet_provider", level="WARNING"),
            self.assertRaises(FatalRunError) as raised,
        ):
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                wait_before_attempt_observation=observe_now,
            )

        self.assertEqual(
            raised.exception.reason,
            "attempt_observation_failed:analysis_stop_failed",
        )
        self.assertNotIn("private", str(raised.exception))
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_start_exception_retains_only_reconciliation(self) -> None:
        calls: list[str] = []

        class FailingStartClient(_ProtocolScript):
            async def start_attempt(
                self,
                command: PreparedAttemptStart,
                /,
            ) -> bytes:
                calls.append("attempt.start")
                self.start_commands.append(command)
                raise RuntimeError("private start diagnostic")

        client = FailingStartClient(calls)
        processor = _AnalysisScript(calls, AnalysisIndeterminate())
        try:
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
            )
        except FatalRunError as exc:
            caught = exc
        else:
            self.fail("start exception did not stop run_one")

        self.assertEqual(caught.reason, "provider_start_delivery_exception")
        self.assertEqual(
            caught.reconciliation,
            StartReconciliationNeeded(
                provider_attempt_key=(
                    client.start_command.provider_attempt_key
                ),
            ),
        )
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
                    "selection",
                    "authority",
                    "analysis_processor",
                    "provider_client",
                    "job_input",
                    "start_command",
                ):
                    self.assertNotIn(name, retained_locals)
                for retained in retained_locals.values():
                    self.assertIsNot(type(retained), VerifiedJobInput)
                    if type(retained) is bytes:
                        self.assertNotIn(b"private", retained)
                    if type(retained) is str:
                        self.assertNotIn("private", retained)
            traceback = traceback.tb_next
        self.assertTrue(found_run_one)
        self.assertEqual(calls, ["input.read", "attempt.start"])
        self.assertEqual(len(client.start_commands), 1)
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_start_retry_control_failure_retains_reconciliation(self) -> None:
        for callback, reason in (
            (AsyncMock(return_value=object()), "start_retry_callback_result"),
            (
                AsyncMock(side_effect=RuntimeError("private control diagnostic")),
                "start_retry_callback_exception",
            ),
        ):
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(
                        ExecutionAttemptUnavailable(
                            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                        ),
                    ),
                )
                with self.assertRaises(FatalRunError) as raised:
                    await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=_AnalysisScript(
                            calls, AnalysisIndeterminate()
                        ),
                        wait_before_start_retry=callback,
                    )

                self.assertEqual(raised.exception.reason, reason)
                self.assertIs(
                    type(raised.exception.reconciliation),
                    StartReconciliationNeeded,
                )
                self.assertNotIn("private", str(raised.exception))

        cancelled = AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=_ProtocolScript(
                    [],
                    start_outcomes=(
                        ExecutionAttemptUnavailable(
                            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                        ),
                    ),
                ),
                analysis_processor=_AnalysisScript([], AnalysisIndeterminate()),
                wait_before_start_retry=cancelled,
            )

    async def test_protocol_failure_preserves_mutation_evidence(
        self,
    ) -> None:
        for failure_reason, certainty, evidence_type in (
            (
                ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                type(None),
            ),
            (
                ProviderProtocolFailureReason.INVALID_SUCCESS_ENVELOPE,
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                StartReconciliationNeeded,
            ),
        ):
            with self.subTest(
                certainty=certainty.value,
            ):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(
                        ProviderProtocolFailure(failure_reason, certainty),
                    ),
                )
                with self.assertRaises(FatalRunError) as raised:
                    await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=_AnalysisScript(
                            calls,
                            AnalysisIndeterminate(),
                        ),
                    )

                caught = raised.exception
                self.assertEqual(
                    caught.reason,
                    f"provider_start_delivery:{failure_reason.value}",
                )
                self.assertIs(type(caught.reconciliation), evidence_type)
                if type(caught.reconciliation) is StartReconciliationNeeded:
                    self.assertIs(
                        caught.reconciliation.protocol_failure_reason,
                        failure_reason,
                    )
                self.assertIsNone(caught.__cause__)
                self.assertIsNone(caught.__context__)
                self.assertEqual(calls, ["input.read", "attempt.start"])

    async def test_input_read_exception_is_a_data_free_fatal_fault(self) -> None:
        calls: list[str] = []

        class FailingInputReadClient(_ProtocolScript):
            async def read_job_input(
                self,
                *,
                job_ref: str,
                analysis_kind_ref: str,
            ) -> bytes:
                if job_ref != JOB_REF or analysis_kind_ref != ANALYSIS_KIND_REF:
                    raise AssertionError("unexpected input read")
                calls.append("input.read")
                raise RuntimeError("private input-read diagnostic")

        client = FailingInputReadClient(calls)
        processor = _AnalysisScript(calls, AnalysisIndeterminate())
        try:
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
            )
        except FatalRunError as exc:
            caught = exc
        else:
            self.fail("input-read exception did not stop run_one")

        self.assertEqual(caught.reason, "provider_input_delivery_exception")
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
                for name in ("analysis_processor", "provider_client"):
                    self.assertNotIn(name, retained_locals)
            traceback = traceback.tb_next
        self.assertTrue(found_run_one)
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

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
                client = _ProtocolScript(
                    calls,
                    input_read_outcomes=(input_read_outcome,),
                )
                processor = _AnalysisScript(calls, AnalysisIndeterminate())

                try:
                    await _run_one(
                        _selection(),
                        authority=_authority(),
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
                            if type(retained) is str:
                                self.assertNotIn("private", retained)
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                self.assertEqual(calls, ["input.read"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.start_command)
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_processor_exception_retains_only_reconciliation(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)

        class FailingProcessor:
            analysis_kind_ref = ANALYSIS_KIND_REF

            async def ensure_ready(self) -> bool:
                return True

            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisIndeterminate:
                if type(request) is not AnalysisRequest:
                    raise AssertionError("unexpected analysis call")
                calls.append("analysis.process")
                raise RuntimeError("private processor diagnostic")

        try:
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=FailingProcessor(),
            )
        except FatalRunError as exc:
            caught = exc
        else:
            self.fail("processor exception did not stop run_one")

        self.assertEqual(caught.reason, "analysis_processor_exception")
        self.assertEqual(
            caught.reconciliation,
            AnalysisReconciliationNeeded(
                reason=AnalysisReconciliationReason.PROCESSOR_EXCEPTION,
                provider_attempt_key=(
                    client.start_command.provider_attempt_key
                ),
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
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
                    "request",
                    "job_input",
                    "provider_client",
                ):
                    self.assertNotIn(name, retained_locals)
                for retained in retained_locals.values():
                    self.assertIsNot(type(retained), VerifiedJobInput)
                    if type(retained) is bytes:
                        self.assertNotIn(b"private", retained)
                    if type(retained) is str:
                        self.assertNotIn("private", retained)
            traceback = traceback.tb_next
        self.assertTrue(found_run_one)
        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process"],
        )
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_terminal_delivery_exceptions_retain_exact_command_evidence(self) -> None:
        class CompleteExceptionClient(_ProtocolScript):
            async def complete_attempt(
                self,
                command: PreparedAttemptComplete,
                /,
            ) -> bytes:
                self._calls.append("attempt.complete")
                self.complete_commands.append(command)
                raise RuntimeError("private complete diagnostic")

        class FailExceptionClient(_ProtocolScript):
            async def fail_attempt(
                self,
                command: PreparedAttemptFail,
                /,
            ) -> bytes:
                self._calls.append("attempt.fail")
                self.fail_commands.append(command)
                raise RuntimeError("private fail diagnostic")

        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                CompleteExceptionClient,
                "provider_complete_delivery_exception",
                CompleteReconciliationNeeded,
                ("provider_client", "complete_command"),
            ),
            (
                ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                FailExceptionClient,
                "provider_fail_delivery_exception",
                FailReconciliationNeeded,
                (
                    "provider_client",
                    "fail_command",
                    "outcome",
                    "failure_code",
                    "failure_message",
                ),
            ),
        )
        for (
            analysis_outcome,
            client_type,
            fatal_reason,
            reconciliation_type,
            removed_locals,
        ) in cases:
            with self.subTest(reason=fatal_reason):
                calls: list[str] = []
                client = client_type(calls)
                processor = _AnalysisScript(calls, analysis_outcome)
                try:
                    await _run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                    )
                except FatalRunError as exc:
                    caught = exc
                else:
                    self.fail("terminal delivery exception did not stop run_one")

                terminal_commands = (
                    client.complete_commands
                    if reconciliation_type is CompleteReconciliationNeeded
                    else client.fail_commands
                )
                self.assertEqual(len(terminal_commands), 1)
                terminal_command = terminal_commands[0]
                self.assertEqual(caught.reason, fatal_reason)
                self.assertEqual(
                    caught.reconciliation,
                    reconciliation_type(
                        reason=(
                            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                        ),
                        provider_attempt_key=(
                            client.start_command.provider_attempt_key
                        ),
                        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                        terminal_command_sha256=(
                            "sha256:"
                            + sha256(terminal_command.canonical_body).hexdigest()
                        ),
                    ),
                )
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
                        for name in removed_locals:
                            self.assertNotIn(name, retained_locals)
                        for retained in retained_locals.values():
                            self.assertIsNot(
                                type(retained),
                                type(terminal_command),
                            )
                    traceback = traceback.tb_next
                self.assertTrue(found_run_one)
                if reconciliation_type is CompleteReconciliationNeeded:
                    self.assertIsNone(client.fail_command)
                else:
                    self.assertIsNone(client.complete_command)

    async def test_wrong_analysis_carrier_stops_before_terminal_delivery(
        self,
    ) -> None:
        class PrivateOutcome:
            def __repr__(self) -> str:
                return "private-outcome-sentinel"

            def __str__(self) -> str:
                return "private-outcome-sentinel"

        calls: list[str] = []
        client = _ProtocolScript(calls)
        processor = _AnalysisScript(calls, PrivateOutcome())

        with self.assertLogs("magnet_provider", logging.ERROR) as logs:
            with self.assertRaises(FatalRunError) as caught:
                await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=processor,
                )

        self.assertEqual(caught.exception.reason, "analysis_outcome_type")
        self.assertIs(
            type(caught.exception.reconciliation),
            AnalysisReconciliationNeeded,
        )
        self.assertIs(
            caught.exception.reconciliation.reason,
            AnalysisReconciliationReason.INVALID_OUTCOME_TYPE,
        )
        assert client.start_command is not None
        self.assertEqual(
            _structured_event_facts(logs.records[-1].getMessage()),
            {
                "provider_event": "analysis_outcome_invalid",
                "request.provider_attempt_key": (
                    client.start_command.provider_attempt_key
                ),
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "implementation_ref": "e01",
                "analysis_kind_ref": ANALYSIS_KIND_REF,
            },
        )
        self.assertNotIn("object at", logs.output[-1])
        self.assertNotIn("private-outcome-sentinel", logs.output[-1])
        self.assertNotIn("private-outcome-sentinel", str(caught.exception))
        self.assertNotIn("private-outcome-sentinel", repr(caught.exception))
        self.assertNotIn(
            "private-outcome-sentinel",
            repr(caught.exception.reconciliation),
        )
        self.assertNotIn("private", "\n".join(logs.output))
        self.assertEqual(calls, ["input.read", "attempt.start", "analysis.process"])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)


if __name__ == "__main__":
    unittest.main()
