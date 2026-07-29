"""Prove one selected Job's ordered Attempt effects and reconciliation races."""

from __future__ import annotations

import asyncio
from base64 import b64encode
from collections.abc import Awaitable, Callable
from dataclasses import fields
from datetime import UTC, datetime
from hashlib import sha256
import logging
import unittest
from unittest.mock import AsyncMock, patch

from magnet_provider.attempt_identity import provider_attempt_key
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    MAX_CANONICAL_RESULT_BYTES,
    PreparedAttemptComplete,
    PreparedAttemptFail,
    ValidatedCompleteResponse,
    prepare_attempt_fail,
)
from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
    AttemptProgressPhase,
    AttemptProgressReporter,
    PreparedAttemptProgress,
    prepare_attempt_progress,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.attempt_start import (
    ATTEMPT_START_REQUEST_SCHEMA_ID,
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    PreparedAttemptStart,
    StartDisposition,
    ValidatedStartResponse,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisFailed,
    ClassifiedAnalysisFailure,
    AnalysisIndeterminate,
    AnalysisOutcome,
    AnalysisProcessorUnavailable,
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
    ControllerValueError,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptReadUnavailable,
    ExecutionAttemptUnavailable,
    FatalRunError,
    FailReconciliationNeeded,
    ExistingInProgress,
    ExistingTerminal,
    InvalidStartResponseEvidence,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InputReadUnavailable,
    JobCancelled,
    JobInputReadUnavailable,
    ProviderJobNotFound,
    ProviderAnalysisProcessor,
    ProviderProtocolClient,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
    RunAuthority,
    ReportedFailurePublication,
    SelectedJob,
    SelectionNotAdmitted,
    StartConflict,
    StartNotDelivered,
    StartReconciliationNeeded,
    StaleSelection,
    TerminalReconciliationReason,
    deliver_retained_terminal_intent,
    run_one,
)
from magnet_provider.job_input import (
    JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
    JOB_INPUT_SCHEMA_ID,
    AdmittedFeedInputFacts,
    VerifiedJobInput,
)
from magnet_provider.run_generation import (
    CreatedAtWindow,
    RunGenerationIdentity,
    run_generation_fingerprint,
)
from magnet_provider.terminal_intent import (
    TerminalCommand,
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentStore,
    TerminalIntentUnavailable,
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
    job_state: str = "submitted",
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


def _drifting_progress_response(command: PreparedAttemptProgress) -> bytes:
    return canonical_json_bytes(
        {
            "condition_code": command.condition_code,
            "execution_attempt_ref": "execution_attempt:sha256:" + "f" * 64,
            "phase": command.phase.value,
            "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
            "updated_at": "2026-07-13T12:34:58Z",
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


def _assert_retry_attribution(
    test_case: unittest.TestCase,
    records: list[logging.LogRecord],
) -> None:
    messages = [record.getMessage() for record in records]
    retry_messages = [m for m in messages if "provider_event=analysis_retry_" in m]
    test_case.assertTrue(retry_messages)
    for message in retry_messages:
        test_case.assertIn("implementation_ref=e01", message)
        test_case.assertIn(f"analysis_kind_ref={ANALYSIS_KIND_REF}", message)
        test_case.assertNotIn("runner_ref=", message)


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


async def _reject_unexpected_terminal_store_retry(
    _store_unavailability: TerminalIntentUnavailable,
) -> bool:
    raise AssertionError("terminal store retry was not expected")


async def _accept_observation_availability(_available: bool) -> bool:
    return True


async def _accept_analysis_availability(_available: bool) -> bool:
    return True


async def _reject_unexpected_analysis_retry() -> bool:
    raise AssertionError("analysis retry was not expected")


async def _wait_until_observation_is_cancelled() -> bool:
    await asyncio.Future()
    raise AssertionError("unreachable")


class _MemoryTerminalIntentStore:
    def __init__(self, calls: list[str] | None = None) -> None:
        self.intent: TerminalIntent | None = None
        self.retained: list[TerminalIntent] = []
        self.cleared: list[TerminalIntent] = []
        self._calls = calls

    def load(self) -> TerminalIntent | None:
        return self.intent

    def retain(
        self,
        *,
        provider_attempt_key: str,
        job_ref: str,
        command: TerminalCommand,
    ) -> TerminalIntent:
        intent = TerminalIntent(
            server_a_origin="https://server-a.test",
            provider_ref=PROVIDER_REF,
            provider_attempt_key=provider_attempt_key,
            job_ref=job_ref,
            command=command,
        )
        if self.intent is not None and self.intent != intent:
            raise AssertionError("terminal intent slot is occupied")
        self.intent = intent
        self.retained.append(intent)
        if self._calls is not None:
            self._calls.append("terminal.retain")
        return intent

    def clear(self, intent: TerminalIntent, /) -> None:
        if self.intent != intent:
            raise AssertionError("terminal intent does not match")
        self.cleared.append(intent)
        self.intent = None
        if self._calls is not None:
            self._calls.append("terminal.clear")


class RunOneLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def _run_one(
        self,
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
        maximum_cancellation_observation_gap_seconds: float = 45,
        terminal_intents: TerminalIntentStore | None = None,
        wait_before_terminal_retention_retry: Callable[
            [TerminalIntentUnavailable], Awaitable[bool]
        ] = _reject_unexpected_terminal_store_retry,
        wait_before_terminal_redelivery: Callable[
            [], Awaitable[bool]
        ] = _reject_unexpected_terminal_redelivery,
        wait_before_terminal_retirement_retry: Callable[
            [TerminalIntentUnavailable], Awaitable[bool]
        ] = _reject_unexpected_terminal_store_retry,
    ) -> object:
        return await run_one(
            selection,
            implementation_ref=implementation_ref,
            authority=authority,
            provider_client=provider_client,
            analysis_processor=analysis_processor,
            terminal_intents=(
                _MemoryTerminalIntentStore()
                if terminal_intents is None
                else terminal_intents
            ),
            report_attempt_observation_availability=(
                report_attempt_observation_availability
            ),
            wait_before_attempt_observation=wait_before_attempt_observation,
            report_analysis_availability=report_analysis_availability,
            wait_before_analysis_retry=wait_before_analysis_retry,
            maximum_cancellation_observation_gap_seconds=(
                maximum_cancellation_observation_gap_seconds
            ),
            wait_before_terminal_retention_retry=(
                wait_before_terminal_retention_retry
            ),
            wait_before_terminal_redelivery=wait_before_terminal_redelivery,
            wait_before_terminal_retirement_retry=(
                wait_before_terminal_retirement_retry
            ),
        )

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
        outcome = await self._run_one(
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
                provider_attempt_key=client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
        self.assertTrue(processor.joined.is_set())
        self.assertEqual(availability, [False])
        self.assertEqual(len(client.attempt_reads), 3)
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
            self._run_one(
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

        outcome = await self._run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(outcome), JobCancelled)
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
            self.assertLogs("magnet_provider.controller", level="WARNING") as logs,
            self.assertRaises(FatalRunError) as raised,
        ):
            await self._run_one(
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
            "attempt_observation_failed:attempt_succeeded_job_submitted",
        )
        self.assertIs(
            raised.exception.reconciliation.reason,  # type: ignore[union-attr]
            AnalysisReconciliationReason.ATTEMPT_OBSERVATION_FAILED,
        )
        self.assertIn(
            "failure_reason=attempt_succeeded_job_submitted",
            logs.records[0].getMessage(),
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
        with (
            self.assertLogs("magnet_provider.controller", level="WARNING"),
            self.assertRaises(FatalRunError) as raised,
        ):
            await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                report_attempt_observation_availability=report,
                wait_before_attempt_observation=wait,
                maximum_cancellation_observation_gap_seconds=0.01,
            )

        self.assertEqual(
            raised.exception.reason,
            "attempt_observation_failed:unavailable_too_long",
        )
        self.assertEqual(availability, [False])
        self.assertTrue(processor.joined.is_set())
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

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
            self.assertLogs("magnet_provider.controller", level="WARNING"),
            self.assertRaises(FatalRunError) as raised,
        ):
            await self._run_one(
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

                operation = self._run_one(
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
            await self._run_one(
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
                    client.start_command.provider_attempt_key  # type: ignore[union-attr]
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
                    await self._run_one(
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

    async def test_unavailable_start_closes_by_commit_certainty(self) -> None:
        cases = (
            (
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                StartNotDelivered,
            ),
            (
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                StartReconciliationNeeded,
            ),
        )
        for certainty, expected_type in cases:
            with self.subTest(certainty=certainty.value):
                calls: list[str] = []
                start_outcome = ExecutionAttemptUnavailable(certainty)
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(start_outcome,),
                )
                processor = _AnalysisScript(calls, AnalysisIndeterminate())

                result = await self._run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=processor,
                )

                self.assertEqual(
                    tuple(field.name for field in fields(start_outcome)),
                    ("commit_certainty",),
                )
                self.assertIs(type(result), expected_type)
                self.assertEqual(
                    tuple(field.name for field in fields(result)),
                    (
                        ("provider_attempt_key", "protocol_failure_reason")
                        if expected_type is StartReconciliationNeeded
                        else ("provider_attempt_key",)
                    ),
                )
                if type(result) is StartReconciliationNeeded:
                    self.assertIsNone(result.protocol_failure_reason)
                self.assertEqual(
                    result.provider_attempt_key,
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

        with self.assertRaises(ControllerValueError) as caught:
            ExecutionAttemptUnavailable("commit_possible")  # type: ignore[arg-type]
        self.assertEqual(
            caught.exception.reason,
            "execution_attempt_commit_certainty",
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

                result = await self._run_one(
                    _selection(),
                    authority=_authority(),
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

        result = await self._run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(fields(client_outcome), ())
        self.assertEqual(result, StaleSelection())
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_input_read_unavailability_returns_one_retryable_fact(self) -> None:
        calls: list[str] = []
        client_outcome = JobInputReadUnavailable()
        client = _ProtocolScript(calls, input_read_outcomes=(client_outcome,))
        processor = _AnalysisScript(calls, AnalysisIndeterminate())
        authority = _authority()

        result = await self._run_one(
            _selection(),
            authority=authority,
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(fields(client_outcome), ())
        self.assertIs(type(result), InputReadUnavailable)
        self.assertEqual(
            tuple(field.name for field in fields(result)),
            ("provider_attempt_key",),
        )
        self.assertEqual(
            result.provider_attempt_key,
            provider_attempt_key(
                provider_ref=PROVIDER_REF,
                run_generation_fingerprint=run_generation_fingerprint(
                    authority.generation
                ),
                job_ref=JOB_REF,
                input_fingerprint=INPUT_FINGERPRINT,
            ),
        )
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.start_command)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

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
            await self._run_one(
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

    async def test_processor_kind_is_checked_before_provider_io(self) -> None:
        for processor_kind, reason in (
            (object(), "processor_analysis_kind_ref"),
            ("other_analysis", "processor_analysis_kind_mismatch"),
        ):
            with self.subTest(reason=reason):
                calls: list[str] = []
                client = _ProtocolScript(calls)
                processor = _AnalysisScript(calls, AnalysisIndeterminate())
                processor.analysis_kind_ref = processor_kind  # type: ignore[assignment]

                with self.assertRaises(FatalRunError) as caught:
                    await self._run_one(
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
            processor.ensure_ready = AsyncMock(  # type: ignore[method-assign]
                side_effect=AssertionError("unexpected processor use")
            )
            result = await self._run_one(
                selection,
                authority=_authority(),
                provider_client=_ProtocolScript(calls),
                analysis_processor=processor,
            )
            self.assertIs(type(result), SelectionNotAdmitted)
            self.assertEqual(calls, [])
            self.assertEqual(processor.requests, [])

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
                    input_read_outcomes=(input_read_outcome,),  # type: ignore[arg-type]
                )
                processor = _AnalysisScript(calls, AnalysisIndeterminate())

                try:
                    await self._run_one(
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

    async def test_unavailable_analysis_retries_inside_one_started_attempt(
        self,
    ) -> None:
        calls: list[str] = []
        preparing_condition = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.PREPARING,
            condition_code="interpreter_unavailable",
        )
        running_condition = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
            condition_code="interpreter_unavailable",
        )
        running_clear = prepare_attempt_progress(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            phase=AttemptProgressPhase.RUNNING,
            condition_code=None,
        )
        client = _ProtocolScript(
            calls,
            progress_outcomes=(
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                _progress_response(preparing_condition),
                _progress_response(running_condition),
                _progress_response(running_clear),
            ),
        )
        outcomes = iter(
            (
                AnalysisUnavailable("interpreter_unavailable"),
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
                outcome = next(outcomes)
                if type(outcome) is AnalysisSucceeded:
                    await progress.report(AttemptProgressPhase.RUNNING)
                return outcome

        availability: list[bool] = []
        retries: list[int] = []

        async def report(available: bool) -> bool:
            availability.append(available)
            calls.append(f"analysis.availability:{str(available).lower()}")
            return True

        async def retry() -> bool:
            retries.append(len(retries) + 1)
            calls.append("analysis.retry_wait")
            return True

        processor = RecoveringProcessor(
            calls,
            AnalysisIndeterminate(),
        )
        with self.assertLogs("magnet_provider.controller", logging.INFO) as logs:
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                report_analysis_availability=report,
                wait_before_analysis_retry=retry,
            )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(calls.count("attempt.start"), 1)
        self.assertEqual(calls.count("analysis.process"), 3)
        self.assertIs(processor.requests[0], processor.requests[1])
        self.assertIs(processor.requests[1], processor.requests[2])
        self.assertIs(
            processor.progress_reporters[0],
            processor.progress_reporters[1],
        )
        self.assertIs(
            processor.progress_reporters[1],
            processor.progress_reporters[2],
        )
        self.assertEqual(availability, [False, True])
        self.assertEqual(retries, [1, 2])
        self.assertEqual(
            [
                (command.phase, command.condition_code)
                for command in client.progress_commands
            ],
            [
                (AttemptProgressPhase.PREPARING, None),
                (AttemptProgressPhase.PREPARING, "interpreter_unavailable"),
                (
                    AttemptProgressPhase.RUNNING,
                    "interpreter_unavailable",
                ),
                (AttemptProgressPhase.RUNNING, None),
            ],
        )
        joined_logs = "\n".join(logs.output)
        _assert_retry_attribution(self, logs.records)
        self.assertIn("provider_event=analysis_retry_started", joined_logs)
        self.assertIn("provider_event=analysis_retry_recovered", joined_logs)
        self.assertIn("retry_count=2", joined_logs)
        self.assertLess(
            joined_logs.index("provider_event=analysis_retry_started"),
            joined_logs.index("provider_event=analysis_retry_recovered"),
        )
        progress_messages = [
            record.getMessage()
            for record in logs.records
            if record.getMessage().startswith("provider_event=progress_confirmed")
        ]
        self.assertLess(
            joined_logs.index(progress_messages[0]),
            joined_logs.index("provider_event=analysis_retry_started"),
        )
        self.assertLess(
            joined_logs.index(progress_messages[-1]),
            joined_logs.index("provider_event=analysis_retry_recovered"),
        )
        self.assertLess(
            calls.index("analysis.availability:false"),
            calls.index("analysis.retry_wait"),
        )
        preparing_progress = [
            index
            for index, call in enumerate(calls)
            if call == "attempt.progress:preparing"
        ]
        self.assertEqual(len(preparing_progress), 2)
        self.assertLess(
            calls.index("analysis.availability:false"),
            preparing_progress[1],
        )
        self.assertLess(
            preparing_progress[1],
            calls.index("analysis.retry_wait"),
        )
        self.assertLess(
            calls.index("analysis.availability:true"),
            calls.index("attempt.complete"),
        )
        running_progress = [
            index
            for index, call in enumerate(calls)
            if call == "attempt.progress:running"
        ]
        self.assertEqual(len(running_progress), 2)
        self.assertLess(
            calls.index("analysis.availability:true"),
            running_progress[1],
        )
        self.assertLess(running_progress[1], calls.index("attempt.complete"))
        self.assertIn(
            f"provider_attempt_key={client.start_command.provider_attempt_key}",
            joined_logs,
        )
        self.assertIn(
            f"execution_attempt_ref={EXECUTION_ATTEMPT_REF}",
            joined_logs,
        )
        self.assertNotIn(JOB_INPUT_TEXT, joined_logs)
        self.assertEqual(len(client.complete_commands), 1)
        self.assertEqual(client.fail_commands, [])

    async def test_declined_analysis_retry_preserves_the_started_attempt(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        availability: list[bool] = []

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        async def decline_retry() -> bool:
            return False

        processor = _AnalysisScript(
            calls,
            AnalysisUnavailable("interpreter_unavailable"),
        )

        async def process(
            request: AnalysisRequest,
            /,
            *,
            progress: AttemptProgressReporter,
        ) -> AnalysisOutcome:
            processor.requests.append(request)
            processor.progress_reporters.append(progress)
            calls.append("analysis.process")
            await progress.report(AttemptProgressPhase.PREPARING)
            return AnalysisUnavailable("interpreter_unavailable")

        processor.process = process  # type: ignore[method-assign]

        with self.assertLogs("magnet_provider.controller", logging.WARNING) as logs:
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                report_analysis_availability=report,
                wait_before_analysis_retry=decline_retry,
            )

        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertIs(result.reason, AnalysisReconciliationReason.INDETERMINATE)
        self.assertEqual(availability, [False])
        self.assertEqual(calls.count("attempt.start"), 1)
        self.assertIn("provider_event=analysis_retry_stopped", logs.output[-1])
        self.assertIn("control_stage=retry_wait", logs.output[-1])
        self.assertIn("retry_count=1", logs.output[-1])
        _assert_retry_attribution(self, logs.records)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_retry_kind_change_is_correlated_and_counted(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        outcomes = iter(
            (
                AnalysisUnavailable("interpreter_unavailable"),
                AnalysisUnavailable("model_dependency_unavailable"),
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
            )
        )
        processor = _AnalysisScript(calls, AnalysisIndeterminate())

        async def process(
            request: AnalysisRequest,
            /,
            *,
            progress: AttemptProgressReporter,
        ) -> AnalysisOutcome:
            processor.requests.append(request)
            processor.progress_reporters.append(progress)
            calls.append("analysis.process")
            await progress.report(AttemptProgressPhase.PREPARING)
            return next(outcomes)

        processor.process = process  # type: ignore[method-assign]
        availability: list[bool] = []
        retries: list[int] = []

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        async def retry() -> bool:
            retries.append(len(retries) + 1)
            return True

        with self.assertLogs("magnet_provider.controller", logging.INFO) as logs:
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=processor,
                report_analysis_availability=report,
                wait_before_analysis_retry=retry,
            )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(availability, [False, True])
        self.assertEqual(retries, [1, 2])
        self.assertEqual(len(processor.requests), 3)
        self.assertIs(processor.requests[0], processor.requests[1])
        self.assertIs(processor.requests[1], processor.requests[2])
        self.assertEqual(
            [command.condition_code for command in client.progress_commands],
            [
                None,
                "interpreter_unavailable",
                "model_dependency_unavailable",
                None,
            ],
        )
        joined_logs = "\n".join(logs.output)
        self.assertIn(
            "provider_event=analysis_retry_kind_changed",
            joined_logs,
        )
        self.assertIn(
            "previous_unavailability_kind=interpreter_unavailable",
            joined_logs,
        )
        self.assertIn(
            "unavailability_kind=model_dependency_unavailable",
            joined_logs,
        )
        messages = [record.getMessage() for record in logs.records]
        _assert_retry_attribution(self, logs.records)
        kind_changed = next(
            message
            for message in messages
            if "provider_event=analysis_retry_kind_changed" in message
        )
        recovered = next(
            message
            for message in messages
            if "provider_event=analysis_retry_recovered" in message
        )
        self.assertIn("retry_count=1", kind_changed)
        self.assertIn("retry_count=2", recovered)
        progress_messages = [
            message
            for message in messages
            if message.startswith("provider_event=progress_confirmed")
        ]
        self.assertLess(
            messages.index(progress_messages[2]),
            messages.index(kind_changed),
        )
        self.assertLess(
            messages.index(progress_messages[-1]),
            messages.index(recovered),
        )

    async def test_retry_condition_failures_do_not_change_terminal_delivery(
        self,
    ) -> None:
        for failure_stage in ("set", "change", "clear"):
            with self.subTest(failure_stage=failure_stage):
                calls: list[str] = []

                class FailingConditionClient(_ProtocolScript):
                    async def report_attempt_progress(
                        self,
                        command: PreparedAttemptProgress,
                        /,
                    ) -> object:
                        self._calls.append(
                            f"attempt.progress:{command.phase.value}"
                        )
                        self.progress_commands.append(command)
                        should_fail = (
                            failure_stage == "set"
                            and command.condition_code
                            == "interpreter_unavailable"
                        ) or (
                            failure_stage == "change"
                            and command.condition_code
                            == "model_dependency_unavailable"
                        ) or (
                            failure_stage == "clear"
                            and command.condition_code is None
                            and len(self.progress_commands) > 1
                        )
                        if should_fail:
                            raise RuntimeError("private condition failure")
                        return _progress_response(command)

                client = FailingConditionClient(calls)
                outcomes = iter(
                    (
                        AnalysisUnavailable("interpreter_unavailable"),
                        AnalysisUnavailable("model_dependency_unavailable"),
                        AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                    )
                )
                processor = _AnalysisScript(calls, AnalysisIndeterminate())

                async def process(
                    request: AnalysisRequest,
                    /,
                    *,
                    progress: AttemptProgressReporter,
                ) -> AnalysisOutcome:
                    processor.requests.append(request)
                    processor.progress_reporters.append(progress)
                    calls.append("analysis.process")
                    await progress.report(AttemptProgressPhase.PREPARING)
                    return next(outcomes)

                processor.process = process  # type: ignore[method-assign]

                async def retry() -> bool:
                    return True

                with self.assertLogs(
                    "magnet_provider.controller",
                    logging.INFO,
                ) as logs:
                    result = await self._run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                        wait_before_analysis_retry=retry,
                    )

                self.assertIs(type(result), AttemptCompleteReceipt)
                self.assertEqual(len(client.complete_commands), 1)
                self.assertEqual(client.fail_commands, [])
                self.assertEqual(
                    [
                        command.condition_code
                        for command in client.progress_commands
                    ],
                    [
                        None,
                        "interpreter_unavailable",
                        "model_dependency_unavailable",
                        None,
                    ],
                )
                diagnostics = [
                    record.getMessage()
                    for record in logs.records
                    if record.getMessage().startswith(
                        "provider_event=progress_unconfirmed"
                    )
                ]
                self.assertEqual(len(diagnostics), 1)
                expected_condition = {
                    "set": '"interpreter_unavailable"',
                    "change": '"model_dependency_unavailable"',
                    "clear": "null",
                }[failure_stage]
                self.assertIn(
                    f"condition_code={expected_condition}",
                    diagnostics[0],
                )
                self.assertIn(
                    "reason=condition_delivery_exception",
                    diagnostics[0],
                )
                self.assertIn("implementation_ref=e01", diagnostics[0])
                self.assertIn(
                    f"analysis_kind_ref={ANALYSIS_KIND_REF}", diagnostics[0]
                )
                self.assertNotIn("runner_ref=", diagnostics[0])
                _assert_retry_attribution(self, logs.records)
                self.assertNotIn("private", "\n".join(logs.output))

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
            await self._run_one(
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

    async def test_impossible_condition_result_requires_reconciliation(
        self,
    ) -> None:
        calls: list[str] = []

        class ImpossibleConditionClient(_ProtocolScript):
            async def report_attempt_progress(
                self,
                command: PreparedAttemptProgress,
                /,
            ) -> object:
                self._calls.append(f"attempt.progress:{command.phase.value}")
                self.progress_commands.append(command)
                if command.condition_code is not None:
                    return object()
                return _progress_response(command)

        client = ImpossibleConditionClient(calls)
        retries = 0

        async def retry() -> bool:
            nonlocal retries
            retries += 1
            return True

        class UnavailableProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisUnavailable:
                del request
                self._calls.append("analysis.process")
                await progress.report(AttemptProgressPhase.PREPARING)
                return AnalysisUnavailable("interpreter_unavailable")

        with self.assertRaises(FatalRunError) as raised:
            await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=UnavailableProcessor(
                    calls,
                    AnalysisIndeterminate(),
                ),
                wait_before_analysis_retry=retry,
            )

        self.assertEqual(raised.exception.reason, "progress_reporting_failure")
        self.assertIsInstance(
            raised.exception.reconciliation,
            AnalysisReconciliationNeeded,
        )
        self.assertEqual(
            [command.condition_code for command in client.progress_commands],
            [None, "interpreter_unavailable"],
        )
        self.assertEqual(retries, 0)

    async def test_retry_cancellation_is_logged_and_joined(self) -> None:
        calls: list[str] = []
        retry_entered = asyncio.Event()
        retry_joined = asyncio.Event()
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
        ) -> AnalysisOutcome:
            processor.requests.append(request)
            processor.progress_reporters.append(progress)
            calls.append("analysis.process")
            await progress.report(AttemptProgressPhase.PREPARING)
            return AnalysisUnavailable("interpreter_unavailable")

        processor.process = process  # type: ignore[method-assign]
        with self.assertLogs("magnet_provider.controller", logging.INFO) as logs:
            result = await asyncio.wait_for(
                self._run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=processor,
                    wait_before_attempt_observation=observe,
                    wait_before_analysis_retry=retry,
                ),
                timeout=5,
            )

        self.assertIs(type(result), JobCancelled)
        self.assertTrue(retry_entered.is_set())
        self.assertTrue(retry_joined.is_set())
        self.assertEqual(calls.count("analysis.process"), 1)
        self.assertEqual(
            [command.condition_code for command in client.progress_commands],
            [None, "interpreter_unavailable"],
        )
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)
        joined_logs = "\n".join(logs.output)
        _assert_retry_attribution(self, logs.records)
        self.assertLess(
            joined_logs.index("provider_event=analysis_retry_started"),
            joined_logs.index("control_stage=task_cancelled"),
        )
        self.assertIn("control_stage=task_cancelled", joined_logs)
        self.assertIn(
            f"provider_attempt_key={client.start_command.provider_attempt_key}",
            joined_logs,
        )
        self.assertIn(
            f"execution_attempt_ref={EXECUTION_ATTEMPT_REF}",
            joined_logs,
        )

    async def test_cancellation_joins_blocked_condition_delivery(self) -> None:
        calls: list[str] = []
        condition_entered = asyncio.Event()
        condition_joined = asyncio.Event()

        class BlockingConditionClient(_ProtocolScript):
            async def report_attempt_progress(
                self,
                command: PreparedAttemptProgress,
                /,
            ) -> object:
                self._calls.append(f"attempt.progress:{command.phase.value}")
                self.progress_commands.append(command)
                if command.condition_code is None:
                    return _progress_response(command)
                condition_entered.set()
                try:
                    await asyncio.Future()
                finally:
                    condition_joined.set()
                raise AssertionError("condition delivery unexpectedly resumed")

        client = BlockingConditionClient(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                _attempt_read_response(job_state="cancelled"),
            ),
        )

        class UnavailableProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisUnavailable:
                del request
                self._calls.append("analysis.process")
                await progress.report(AttemptProgressPhase.PREPARING)
                return AnalysisUnavailable("interpreter_unavailable")

        async def observe() -> bool:
            await condition_entered.wait()
            return True

        result = await asyncio.wait_for(
            self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=UnavailableProcessor(
                    calls,
                    AnalysisIndeterminate(),
                ),
                wait_before_attempt_observation=observe,
            ),
            timeout=5,
        )

        self.assertIs(type(result), JobCancelled)
        self.assertTrue(condition_entered.is_set())
        self.assertTrue(condition_joined.is_set())
        self.assertEqual(
            [command.condition_code for command in client.progress_commands],
            [None, "interpreter_unavailable"],
        )
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_declined_unavailable_publication_stops_before_retry(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        availability: list[bool] = []
        retries: list[int] = []

        async def report(available: bool) -> bool:
            availability.append(available)
            return False

        async def retry() -> bool:
            retries.append(1)
            return True

        with self.assertLogs("magnet_provider.controller", logging.WARNING) as logs:
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=_AnalysisScript(
                    calls,
                    AnalysisUnavailable("interpreter_unavailable"),
                ),
                report_analysis_availability=report,
                wait_before_analysis_retry=retry,
            )

        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertEqual(availability, [False])
        self.assertEqual(retries, [])
        rendered_logs = "\n".join(logs.output)
        self.assertNotIn(
            "provider_event=analysis_retry_started",
            rendered_logs,
        )
        self.assertIn("control_stage=unavailable_publication", logs.output[-1])
        self.assertIn("retry_count=0", logs.output[-1])
        _assert_retry_attribution(self, logs.records)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_declined_recovery_publication_holds_determinate_result(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        availability: list[bool] = []

        class RecoveringProcessor(_AnalysisScript):
            def __init__(self) -> None:
                super().__init__(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                )
                self._first = True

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
                if self._first:
                    self._first = False
                    return AnalysisUnavailable("interpreter_unavailable")
                return AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)

        async def report(available: bool) -> bool:
            availability.append(available)
            return available is False

        async def retry() -> bool:
            return True

        with self.assertLogs("magnet_provider.controller", logging.WARNING) as logs:
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=RecoveringProcessor(),
                report_analysis_availability=report,
                wait_before_analysis_retry=retry,
            )

        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertEqual(availability, [False, True])
        self.assertIn("control_stage=recovery_publication", logs.output[-1])
        self.assertIn("retry_count=1", logs.output[-1])
        _assert_retry_attribution(self, logs.records)
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_indeterminate_analysis_holds_without_terminal_submission(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)
        outcome = AnalysisIndeterminate()
        processor = _AnalysisScript(calls, outcome)

        result = await self._run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertEqual(tuple(fields(outcome)), ())
        self.assertIs(type(result), AnalysisReconciliationNeeded)
        self.assertIs(
            result.reason,
            AnalysisReconciliationReason.INDETERMINATE,
        )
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
            await self._run_one(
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
                    client.start_command.provider_attempt_key  # type: ignore[union-attr]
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

    def test_run_authority_respects_terminal_envelope(self) -> None:
        transport_maximum = MAX_CANONICAL_RESULT_BYTES
        failure_policy = AnalysisFailurePolicy(
            (AnalysisFailureRule(FAILURE_KIND, None),)
        )
        authority = RunAuthority(
            generation=_generation(),
            result_schema_id=RESULT_SCHEMA_ID,
            maximum_result_bytes=transport_maximum,
            failure_policy=failure_policy,
        )
        self.assertEqual(authority.maximum_result_bytes, transport_maximum)
        with self.assertRaises(ControllerValueError) as caught:
            RunAuthority(
                generation=_generation(),
                result_schema_id=RESULT_SCHEMA_ID,
                maximum_result_bytes=transport_maximum + 1,
                failure_policy=failure_policy,
            )
        self.assertEqual(caught.exception.reason, "maximum_result_bytes")
        with self.assertRaises(ControllerValueError) as caught:
            RunAuthority(
                generation=_generation(),
                result_schema_id=RESULT_SCHEMA_ID,
                maximum_result_bytes=transport_maximum,
                failure_policy=object(),  # type: ignore[arg-type]
            )
        self.assertEqual(caught.exception.reason, "analysis_failure_policy_type")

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

        with self.assertLogs("magnet_provider.controller", logging.INFO) as logs:
            result = await self._run_one(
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
                    "schema_id": ATTEMPT_START_REQUEST_SCHEMA_ID,
                }
            ),
        )
        self.assertEqual(
            client.start_command.provider_ref,  # type: ignore[union-attr]
            PROVIDER_REF,
        )
        self.assertEqual(len(processor.requests), 1)
        request = processor.requests[0]
        self.assertEqual(
            tuple(field.name for field in fields(AnalysisRequest)),
            ("provider_attempt_key", "job_input"),
        )
        self.assertEqual(request.provider_attempt_key, expected_attempt_key)
        self.assertEqual(request.job_input.specification_text, JOB_INPUT_TEXT)
        self.assertIsNotNone(client.fail_command)
        self.assertEqual(
            client.fail_command.canonical_body,  # type: ignore[union-attr]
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
        self.assertIn(f"job_ref={JOB_REF}", messages[0])
        self.assertIn("provider_event=attempt_failed", messages[1])
        self.assertIn(f"failure_code={FAILURE_CODE}", messages[1])
        self.assertIn("replayed=false", messages[1])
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

        with self.assertLogs("magnet_provider.controller", logging.WARNING) as logs:
            result = await self._run_one(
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
            AnalysisReconciliationReason.FAILURE_HELD,  # type: ignore[union-attr]
        )
        self.assertIsNone(client.fail_command)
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
        terminal_intents = _MemoryTerminalIntentStore(calls)

        result = await self._run_one(
            _selection(),
            authority=authority,
            provider_client=client,
            analysis_processor=processor,
            terminal_intents=terminal_intents,
        )

        self.assertEqual(
            calls,
            [
                "input.read",
                "attempt.start",
                "analysis.process",
                "terminal.retain",
                "attempt.complete",
                "terminal.clear",
            ],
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

    async def test_retention_failure_preserves_terminal_reconciliation(self) -> None:
        calls: list[str] = []

        class RejectingStore(_MemoryTerminalIntentStore):
            def retain(self, **_arguments: object) -> TerminalIntent:
                raise TerminalIntentError("retain", "filesystem_unavailable")

        with self.assertLogs("magnet_provider.controller", level="WARNING") as logs:
            with self.assertRaises(FatalRunError) as raised:
                await self._run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=_ProtocolScript(calls),
                    analysis_processor=_AnalysisScript(
                        calls,
                        AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                    ),
                    terminal_intents=RejectingStore(),
                )

        evidence = raised.exception.reconciliation
        self.assertIs(type(evidence), CompleteReconciliationNeeded)
        self.assertIs(
            evidence.reason,
            TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
        )
        self.assertIn(
            "operation=retain reason=filesystem_unavailable",
            logs.output[0],
        )
        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process"],
        )

    async def test_transient_store_retries_forward_process_evidence(
        self,
    ) -> None:
        calls: list[str] = []
        retention_waits: list[tuple[str, str]] = []
        retirement_waits: list[tuple[str, str]] = []

        class TemporarilyUnavailableStore(_MemoryTerminalIntentStore):
            retention_failures = 2
            retirement_failures = 2

            def retain(
                self,
                *,
                provider_attempt_key: str,
                job_ref: str,
                command: TerminalCommand,
            ) -> TerminalIntent:
                if self.retention_failures:
                    self.retention_failures -= 1
                    raise TerminalIntentUnavailable(
                        "retain", "filesystem_unavailable"
                    )
                return super().retain(
                    provider_attempt_key=provider_attempt_key,
                    job_ref=job_ref,
                    command=command,
                )

            def clear(self, intent: TerminalIntent, /) -> None:
                if self.retirement_failures:
                    self.retirement_failures -= 1
                    raise TerminalIntentUnavailable(
                        "clear", "filesystem_unavailable"
                    )
                super().clear(intent)

        async def wait_before_retention_retry(
            store_unavailability: TerminalIntentUnavailable,
        ) -> bool:
            retention_waits.append(
                (
                    store_unavailability.operation,
                    store_unavailability.reason,
                )
            )
            return True

        async def wait_before_retirement_retry(
            store_unavailability: TerminalIntentUnavailable,
        ) -> bool:
            retirement_waits.append(
                (
                    store_unavailability.operation,
                    store_unavailability.reason,
                )
            )
            return True

        # The controller forwards the typed store cause to the process-owned
        # reporting seam instead of adding one warning per polling retry.
        with self.assertNoLogs("magnet_provider.controller", level="WARNING"):
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=_ProtocolScript(calls),
                analysis_processor=_AnalysisScript(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                ),
                terminal_intents=TemporarilyUnavailableStore(calls),
                wait_before_terminal_retention_retry=(
                    wait_before_retention_retry
                ),
                wait_before_terminal_retirement_retry=(
                    wait_before_retirement_retry
                ),
            )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(
            retention_waits,
            [
                ("retain", "filesystem_unavailable"),
                ("retain", "filesystem_unavailable"),
            ],
        )
        self.assertEqual(
            retirement_waits,
            [
                ("clear", "filesystem_unavailable"),
                ("clear", "filesystem_unavailable"),
            ],
        )
        self.assertEqual(
            calls,
            [
                "input.read",
                "attempt.start",
                "analysis.process",
                "terminal.retain",
                "attempt.complete",
                "terminal.clear",
            ],
        )

    async def test_declined_retention_retry_preserves_exact_reconciliation(
        self,
    ) -> None:
        calls: list[str] = []

        class UnavailableStore(_MemoryTerminalIntentStore):
            failure = TerminalIntentUnavailable(
                "retain", "filesystem_unavailable"
            )
            attempted: tuple[str, str, TerminalCommand] | None = None

            def retain(
                self,
                *,
                provider_attempt_key: str,
                job_ref: str,
                command: TerminalCommand,
            ) -> TerminalIntent:
                self.attempted = (provider_attempt_key, job_ref, command)
                raise self.failure

        store = UnavailableStore(calls)
        retries = 0

        async def decline_retry(
            store_unavailability: TerminalIntentUnavailable,
        ) -> bool:
            nonlocal retries
            self.assertIs(store_unavailability, store.failure)
            retries += 1
            return False

        with self.assertNoLogs("magnet_provider.controller", level="WARNING"):
            with self.assertRaises(FatalRunError) as raised:
                await self._run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=_ProtocolScript(calls),
                    analysis_processor=_AnalysisScript(
                        calls,
                        AnalysisSucceeded(
                            RESULT_SCHEMA_ID,
                            CANONICAL_RESULT,
                        ),
                    ),
                    terminal_intents=store,
                    wait_before_terminal_retention_retry=decline_retry,
                )

        self.assertEqual(retries, 1)
        self.assertIsNone(store.intent)
        attempted = store.attempted
        if attempted is None:
            raise AssertionError("terminal retention was not attempted")
        provider_attempt_key, job_ref, command = attempted
        self.assertEqual(job_ref, JOB_REF)
        self.assertEqual(
            raised.exception.reconciliation,
            CompleteReconciliationNeeded(
                reason=(
                    TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                ),
                provider_attempt_key=provider_attempt_key,
                execution_attempt_ref=command.execution_attempt_ref,
                terminal_command_sha256=(
                    "sha256:" + sha256(command.canonical_body).hexdigest()
                ),
            ),
        )
        self.assertEqual(
            calls,
            ["input.read", "attempt.start", "analysis.process"],
        )

    async def test_declined_retirement_retry_preserves_durable_intent(
        self,
    ) -> None:
        calls: list[str] = []

        class UnavailableStore(_MemoryTerminalIntentStore):
            failure = TerminalIntentUnavailable(
                "clear", "filesystem_unavailable"
            )

            def clear(self, intent: TerminalIntent, /) -> None:
                raise self.failure

        store = UnavailableStore(calls)
        retries = 0

        async def decline_retry(
            store_unavailability: TerminalIntentUnavailable,
        ) -> bool:
            nonlocal retries
            self.assertIs(store_unavailability, store.failure)
            retries += 1
            return False

        with self.assertNoLogs("magnet_provider.controller", level="WARNING"):
            with self.assertRaises(FatalRunError) as raised:
                await self._run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=_ProtocolScript(calls),
                    analysis_processor=_AnalysisScript(
                        calls,
                        AnalysisSucceeded(
                            RESULT_SCHEMA_ID,
                            CANONICAL_RESULT,
                        ),
                    ),
                    terminal_intents=store,
                    wait_before_terminal_retirement_retry=decline_retry,
                )

        self.assertEqual(retries, 1)
        self.assertEqual(
            raised.exception.reason,
            "terminal_intent_retirement_filesystem_unavailable",
        )
        self.assertIsNone(raised.exception.reconciliation)
        self.assertIsNotNone(store.intent)
        self.assertEqual(store.cleared, [])
        self.assertEqual(
            calls,
            [
                "input.read",
                "attempt.start",
                "analysis.process",
                "terminal.retain",
                "attempt.complete",
            ],
        )

    async def test_one_delivery_terminal_outcomes_preserve_intent(self) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                CompleteReconciliationNeeded,
                "attempt.complete",
            ),
            (
                ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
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
                    "protocol_failure_reason",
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
                        client = _ProtocolScript(
                            calls,
                            complete_outcomes=(terminal_outcome,),
                        )
                    else:
                        client = _ProtocolScript(
                            calls,
                            fail_outcomes=(terminal_outcome,),
                        )
                    processor = _AnalysisScript(calls, analysis_outcome)

                    result = await self._run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=processor,
                        wait_before_terminal_redelivery=(
                            _decline_terminal_redelivery
                            if type(terminal_outcome)
                            is ExecutionAttemptUnavailable
                            else _reject_unexpected_terminal_redelivery
                        ),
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

    async def test_complete_conflict_resolves_late_job_cancellation(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            complete_outcomes=(ExecutionAttemptConflict(),),
            attempt_read_outcomes=(
                _attempt_read_response(),
                _attempt_read_response(job_state="cancelled"),
            ),
        )

        result = await self._run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=_AnalysisScript(
                calls,
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
            ),
        )

        self.assertEqual(
            result,
            JobCancelled(
                provider_attempt_key=(
                    client.start_command.provider_attempt_key  # type: ignore[union-attr]
                ),
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
        self.assertIsNotNone(client.complete_command)
        self.assertEqual(
            client.attempt_reads,
            [EXECUTION_ATTEMPT_REF, EXECUTION_ATTEMPT_REF],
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

                    result = await self._run_one(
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

    async def test_terminal_redelivery_preserves_or_resolves_prior_ambiguity(
        self,
    ) -> None:
        cases = (
            (
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                True,
            ),
            (
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
                TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                False,
            ),
            (
                ExecutionAttemptNotFound(),
                TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND,
                True,
            ),
            (
                ExecutionAttemptConflict(),
                TerminalReconciliationReason.EXECUTION_ATTEMPT_CONFLICT,
                True,
            ),
        )
        for final_outcome, expected_reason, returns_outcome in cases:
            with self.subTest(final_outcome=type(final_outcome).__name__):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    complete_outcomes=(
                        ExecutionAttemptUnavailable(
                            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                        ),
                        final_outcome,
                    ),
                )
                waits = iter(
                    (True, False)
                    if type(final_outcome) is ExecutionAttemptUnavailable
                    else (True,)
                )

                async def wait_before_redelivery() -> bool:
                    return next(waits)

                operation = self._run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=_AnalysisScript(
                        calls,
                        AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                    ),
                    wait_before_terminal_redelivery=wait_before_redelivery,
                )
                if returns_outcome:
                    evidence = await operation
                else:
                    with self.assertRaises(FatalRunError) as raised:
                        await operation
                    evidence = raised.exception.reconciliation

                self.assertIs(type(evidence), CompleteReconciliationNeeded)
                self.assertIs(evidence.reason, expected_reason)
                self.assertEqual(len(client.complete_commands), 2)

    async def test_prior_delivery_ambiguity_cannot_be_downgraded(self) -> None:
        calls: list[str] = []
        store = _MemoryTerminalIntentStore(calls)
        command = prepare_attempt_fail(
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            failure_code=FAILURE_CODE,
            failure_message=FAILURE_MESSAGE,
        )
        intent = store.retain(
            provider_attempt_key="magnet-provider.v1:" + "a" * 64,
            job_ref=JOB_REF,
            command=command,
        )
        client = _ProtocolScript(
            calls,
            fail_outcomes=(
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
            ),
        )

        with self.assertRaises(FatalRunError) as raised:
            await deliver_retained_terminal_intent(
                intent,
                terminal_intents=store,
                provider_client=client,
                prior_delivery_commit_possible=True,
                wait_before_redelivery=_reject_unexpected_terminal_redelivery,
                wait_before_retirement_retry=(
                    _reject_unexpected_terminal_store_retry
                ),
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
        self.assertEqual(store.intent, intent)

    async def test_terminal_delivery_exceptions_retain_exact_intent(self) -> None:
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
                    await self._run_one(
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
                            client.start_command.provider_attempt_key  # type: ignore[union-attr]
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

    async def test_terminal_protocol_failures_retain_cause_and_exact_intent(
        self,
    ) -> None:
        cases = (
            (
                AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                "complete",
                CompleteReconciliationNeeded,
            ),
            (
                ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                "fail",
                FailReconciliationNeeded,
            ),
        )
        for analysis_outcome, stage, evidence_type in cases:
            for certainty, failure_reason in (
                (
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ),
                (
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                    ProviderProtocolFailureReason.INVALID_SUCCESS_ENVELOPE,
                ),
            ):
                with self.subTest(stage=stage, certainty=certainty.value):
                    calls: list[str] = []
                    protocol_failure = ProviderProtocolFailure(
                        failure_reason,
                        certainty,
                    )
                    client = _ProtocolScript(
                        calls,
                        complete_outcomes=(protocol_failure,),
                        fail_outcomes=(protocol_failure,),
                    )

                    with self.assertRaises(FatalRunError) as raised:
                        await self._run_one(
                            _selection(),
                            authority=_authority(),
                            provider_client=client,
                            analysis_processor=_AnalysisScript(
                                calls,
                                analysis_outcome,
                            ),
                        )

                    command = (
                        client.complete_command
                        if stage == "complete"
                        else client.fail_command
                    )
                    self.assertIsNotNone(command)
                    evidence = raised.exception.reconciliation
                    self.assertIs(type(evidence), evidence_type)
                    self.assertEqual(
                        evidence.provider_attempt_key,
                        client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                    )
                    self.assertEqual(
                        evidence.execution_attempt_ref,
                        EXECUTION_ATTEMPT_REF,
                    )
                    self.assertEqual(
                        evidence.terminal_command_sha256,
                        "sha256:" + sha256(command.canonical_body).hexdigest(),  # type: ignore[union-attr]
                    )
                    self.assertIs(
                        evidence.reason,
                        (
                            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                            if certainty
                            is ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                            else TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                        ),
                    )
                    self.assertIs(
                        evidence.protocol_failure_reason,
                        failure_reason,
                    )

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
                with self.assertRaises(ControllerValueError) as caught:
                    result_type(
                        reason=(
                            TerminalReconciliationReason.EXECUTION_ATTEMPT_NOT_FOUND
                        ),
                        provider_attempt_key="magnet-provider.v1:" + "1" * 64,
                        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                        terminal_command_sha256="sha256:" + "2" * 64,
                        protocol_failure_reason=(
                            ProviderProtocolFailureReason.AUTHENTICATION_FAILED
                        ),
                    )
                self.assertEqual(
                    caught.exception.reason,
                    "terminal_protocol_failure_reason",
                )

    def test_analysis_reconciliation_reason_is_closed(self) -> None:
        with self.assertRaises(ControllerValueError) as caught:
            AnalysisReconciliationNeeded(
                reason="analysis_indeterminate",  # type: ignore[arg-type]
                provider_attempt_key="magnet-provider.v1:" + "1" * 64,
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            )

        self.assertEqual(
            caught.exception.reason,
            "analysis_reconciliation_reason",
        )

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
                    await self._run_one(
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
        processor = _AnalysisScript(calls, PrivateOutcome())  # type: ignore[arg-type]

        with self.assertLogs("magnet_provider.controller", logging.ERROR) as logs:
            with self.assertRaises(FatalRunError) as caught:
                await self._run_one(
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
        self.assertIn("provider_event=analysis_outcome_invalid", logs.output[-1])
        self.assertIn(
            f"provider_attempt_key={client.start_command.provider_attempt_key}",
            logs.output[-1],
        )
        self.assertIn(
            f"execution_attempt_ref={EXECUTION_ATTEMPT_REF}",
            logs.output[-1],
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

    def test_analysis_unavailability_requires_a_safe_kind(self) -> None:
        for kind in (
            "",
            "bad-kind",
            "UPPER",
            "two__segments",
            "trailing_",
            "x" * 129,
            1,
        ):
            with self.subTest(kind=kind):
                with self.assertRaises(ControllerValueError) as caught:
                    AnalysisUnavailable(kind)  # type: ignore[arg-type]
                self.assertEqual(
                    caught.exception.reason,
                    "invalid_analysis_unavailability",
                )

    def test_analysis_unavailability_kinds_are_progress_conditions(self) -> None:
        for kind in (
            "a",
            "interpreter_unavailable",
            "a0_b1_c2",
            "x" * 128,
        ):
            with self.subTest(kind=kind):
                unavailable = AnalysisUnavailable(kind)
                command = prepare_attempt_progress(
                    execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                    phase=AttemptProgressPhase.PREPARING,
                    condition_code=unavailable.kind,
                )

                self.assertEqual(command.condition_code, unavailable.kind)

    async def test_unavailability_cannot_escape_the_retry_boundary(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(calls)

        with patch(
            "magnet_provider.controller._process_while_job_is_active",
            new=AsyncMock(
                return_value=AnalysisUnavailable("interpreter_unavailable")
            ),
        ):
            with self.assertLogs(
                "magnet_provider.controller", logging.ERROR
            ) as logs:
                with self.assertRaises(FatalRunError) as caught:
                    await self._run_one(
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
        self.assertIn(
            "provider_event=analysis_retry_boundary_violation",
            logs.output[-1],
        )
        _assert_retry_attribution(self, logs.records)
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
            await self._run_one(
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

        with self.assertLogs("magnet_provider.controller", logging.WARNING) as logs:
            with self.assertRaises(FatalRunError) as raised:
                await self._run_one(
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
        message = logs.records[0].getMessage()
        self.assertIn(
            "provider_attempt_key="
            f"{client.start_command.provider_attempt_key}",
            message,
        )
        self.assertIn(f"execution_attempt_ref={EXECUTION_ATTEMPT_REF}", message)
        self.assertIn("policy_reason=analysis_failure_message_missing", message)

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

        with self.assertLogs("magnet_provider.controller", logging.INFO) as logs:
            result = await self._run_one(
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
        self.assertEqual(
            [message.split(" ", 1)[0] for message in messages],
            [
                "provider_event=attempt_started",
                "provider_event=progress_confirmed",
                "provider_event=progress_confirmed",
                "provider_event=attempt_completed",
            ],
        )
        for message in messages:
            self.assertIn(
                f"provider_attempt_key={expected_attempt_key}",
                message,
            )
            self.assertIn(
                f"execution_attempt_ref={EXECUTION_ATTEMPT_REF}",
                message,
            )
            self.assertNotIn("private", message)
            self.assertNotIn("opaque generic result", message)
        self.assertIn(f"job_ref={JOB_REF}", messages[0])
        self.assertIn("replayed=false", messages[-1])

    async def test_remote_progress_failures_do_not_replace_analysis(self) -> None:
        class ProgressingProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> ClassifiedAnalysisFailure:
                self._calls.append("analysis.process")
                await progress.report(AttemptProgressPhase.PREPARING)
                return ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE)

        cases = (
            (
                canonical_json_bytes({}),
                "invalid_response:invalid_response_shape",
            ),
            ("drift", "response_drift:execution_attempt_ref_mismatch"),
            (
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                "delivery_unavailable:commit_possible",
            ),
            (ExecutionAttemptNotFound(), "attempt_not_found"),
            (ExecutionAttemptConflict(), "attempt_conflict"),
            (
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
                "protocol:authentication_failed:proven_not_committed",
            ),
        )
        for scripted_outcome, expected_reason in cases:
            with self.subTest(reason=expected_reason):
                calls: list[str] = []

                class ProgressClient(_ProtocolScript):
                    async def report_attempt_progress(
                        self,
                        command: PreparedAttemptProgress,
                        /,
                    ) -> object:
                        self._calls.append(
                            f"attempt.progress:{command.phase.value}"
                        )
                        if scripted_outcome == "drift":
                            return _drifting_progress_response(command)
                        return scripted_outcome

                with self.assertLogs(
                    "magnet_provider.controller",
                    level="WARNING",
                ) as logs:
                    result = await self._run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=ProgressClient(calls),
                        analysis_processor=ProgressingProcessor(
                            calls,
                            AnalysisIndeterminate(),
                        ),
                    )

                self.assertIs(type(result), AttemptFailReceipt)
                self.assertEqual(
                    calls,
                    [
                        "input.read",
                        "attempt.start",
                        "analysis.process",
                        "attempt.progress:preparing",
                        "attempt.fail",
                    ],
                )
                message = logs.records[0].getMessage()
                self.assertIn("provider_event=progress_unconfirmed", message)
                self.assertIn("phase=preparing", message)
                self.assertIn("condition_code=null", message)
                self.assertIn(f"reason={expected_reason}", message)

    async def test_progress_methods_submit_complete_retained_snapshots(self) -> None:
        calls: list[str] = []

        class FirstUnconfirmedClient(_ProtocolScript):
            async def report_attempt_progress(
                self,
                command: PreparedAttemptProgress,
                /,
            ) -> object:
                self._calls.append(f"attempt.progress:{command.phase.value}")
                self.progress_commands.append(command)
                if len(self.progress_commands) == 1:
                    return ExecutionAttemptUnavailable(
                        ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                    )
                return _progress_response(command)

        client = FirstUnconfirmedClient(calls)

        class SnapshotProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisSucceeded:
                del request
                self._calls.append("analysis.process")
                await progress.report(AttemptProgressPhase.PREPARING)
                await progress.report(AttemptProgressPhase.PREPARING)
                await progress.report_condition("interpreter_deadline_exceeded")
                await progress.report_condition("interpreter_deadline_exceeded")
                await progress.report(AttemptProgressPhase.RUNNING)
                await progress.report_condition("null")
                await progress.report_condition(None)
                await progress.report_condition(None)
                return AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)

        with self.assertLogs("magnet_provider.controller", logging.INFO) as logs:
            result = await self._run_one(
                _selection(),
                authority=_authority(),
                provider_client=client,
                analysis_processor=SnapshotProcessor(
                    calls,
                    AnalysisIndeterminate(),
                ),
            )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertEqual(
            [
                (command.phase, command.condition_code)
                for command in client.progress_commands
            ],
            [
                (AttemptProgressPhase.PREPARING, None),
                (
                    AttemptProgressPhase.PREPARING,
                    "interpreter_deadline_exceeded",
                ),
                (
                    AttemptProgressPhase.RUNNING,
                    "interpreter_deadline_exceeded",
                ),
                (AttemptProgressPhase.RUNNING, "null"),
                (AttemptProgressPhase.RUNNING, None),
            ],
        )
        progress_messages = [
            record.getMessage()
            for record in logs.records
            if record.getMessage().startswith("provider_event=progress_confirmed")
        ]
        self.assertEqual(len(progress_messages), 4)
        self.assertIn(
            'phase=running condition_code="interpreter_deadline_exceeded"',
            progress_messages[1],
        )
        self.assertIn('phase=running condition_code="null"', progress_messages[2])
        self.assertIn("phase=running condition_code=null", progress_messages[-1])
        unconfirmed_messages = [
            record.getMessage()
            for record in logs.records
            if record.getMessage().startswith("provider_event=progress_unconfirmed")
        ]
        self.assertEqual(len(unconfirmed_messages), 1)
        self.assertIn(
            "phase=preparing condition_code=null",
            unconfirmed_messages[0],
        )

    async def test_progress_rejects_missing_phase_and_phase_regression(self) -> None:
        for scenario in ("condition_before_phase", "phase_regression"):
            with self.subTest(scenario=scenario):
                calls: list[str] = []
                client = _ProtocolScript(calls)

                class InvalidProgressProcessor(_AnalysisScript):
                    async def process(
                        self,
                        request: AnalysisRequest,
                        /,
                        *,
                        progress: AttemptProgressReporter,
                    ) -> AnalysisSucceeded:
                        del request
                        self._calls.append("analysis.process")
                        if scenario == "condition_before_phase":
                            await progress.report_condition(
                                "interpreter_deadline_exceeded"
                            )
                        else:
                            await progress.report(AttemptProgressPhase.PREPARING)
                            await progress.report(AttemptProgressPhase.RUNNING)
                            await progress.report(AttemptProgressPhase.PREPARING)
                        return AnalysisSucceeded(
                            RESULT_SCHEMA_ID,
                            CANONICAL_RESULT,
                        )

                with self.assertRaises(FatalRunError) as raised:
                    await self._run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=client,
                        analysis_processor=InvalidProgressProcessor(
                            calls,
                            AnalysisIndeterminate(),
                        ),
                    )

                self.assertEqual(
                    raised.exception.reason,
                    "progress_reporting_failure",
                )
                self.assertEqual(
                    len(client.progress_commands),
                    0 if scenario == "condition_before_phase" else 2,
                )

    async def test_impossible_progress_result_requires_reconciliation(self) -> None:
        class ProgressingProcessor(_AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisSucceeded:
                del request
                self._calls.append("analysis.process")
                await progress.report(AttemptProgressPhase.PREPARING)
                return AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)

        for progress_outcome in (
            object(),
            RuntimeError("private progress adapter diagnostic"),
        ):
            with self.subTest(outcome=type(progress_outcome).__name__):
                calls: list[str] = []
                with self.assertRaises(FatalRunError) as raised:
                    await self._run_one(
                        _selection(),
                        authority=_authority(),
                        provider_client=_ProtocolScript(
                            calls,
                            progress_outcomes=(progress_outcome,),
                        ),
                        analysis_processor=ProgressingProcessor(
                            calls,
                            AnalysisIndeterminate(),
                        ),
                    )

                self.assertEqual(
                    raised.exception.reason,
                    "progress_reporting_failure",
                )
                self.assertIsInstance(
                    raised.exception.reconciliation,
                    AnalysisReconciliationNeeded,
                )
                self.assertIs(
                    raised.exception.reconciliation.reason,
                    AnalysisReconciliationReason.PROGRESS_REPORTING_FAILURE,
                )
                self.assertIsNone(raised.exception.__cause__)
                self.assertIsNone(raised.exception.__context__)
                self.assertNotIn("private", str(raised.exception))

    async def test_replayed_start_never_opens_analysis(self) -> None:
        cases = (
            ("in_progress", ExistingInProgress, StartDisposition.REPLAYED_IN_PROGRESS),
            ("succeeded", ExistingTerminal, StartDisposition.REPLAYED_SUCCEEDED),
            ("failed", ExistingTerminal, StartDisposition.REPLAYED_FAILED),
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

                result = await self._run_one(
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
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(start_response,),
                )
                processor = _AnalysisScript(
                    calls,
                    ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                )

                try:
                    await self._run_one(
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
                    client.start_command.provider_attempt_key,  # type: ignore[union-attr]
                )
                if type(evidence) is InvalidStartResponseEvidence:
                    self.assertFalse(hasattr(evidence, "response"))
                    self.assertEqual(
                        tuple(field.name for field in fields(evidence)),
                        ("reason", "provider_attempt_key"),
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
                client = _ProtocolScript(
                    calls,
                    complete_outcomes=(complete_response,),
                )
                processor = _AnalysisScript(
                    calls,
                    AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT),
                )

                try:
                    await self._run_one(
                        _selection(),
                        authority=_authority(),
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
                self.assertEqual(evidence.reason, reason.split(":", 1)[1])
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
                            "reason",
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
                            "reason",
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
                client = _ProtocolScript(calls, fail_outcomes=(fail_response,))
                processor = _AnalysisScript(
                    calls,
                    ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
                )

                try:
                    await self._run_one(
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
                self.assertEqual(evidence.reason, reason.split(":", 1)[1])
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
                            "reason",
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
                            self.assertIsNot(
                                type(retained),
                                ClassifiedAnalysisFailure,
                            )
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
