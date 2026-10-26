"""Prove one selected Job's ordered Attempt effects and lifecycle races."""

from __future__ import annotations

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.api import ProviderAPI
from provider_core.signing import SigningIdentity
from provider_core.transport import HttpResponse

import ast
import asyncio
from base64 import b64encode
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
import logging
import json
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
from magnet_provider.run_outcome import TerminalHandoffAccepted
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
    AttemptProgressPhase,
    AttemptProgressReporter,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.controller import run_one
from magnet_provider.run_outcome import (
    AnalysisProcessorUnavailable,
    AttemptStateContradiction,
    AttemptExpired,
    AttemptObservationGapExpired,
    AttemptRecoveryPending,
    CompleteDeliveryUncertainty,
    FatalRunError,
    FailDeliveryUncertainty,
    ExistingInProgress,
    ExistingTerminal,
    InputReadUnavailable,
    JobCancelled,
    SelectionNotAdmitted,
    StartConflict,
    StartCommitUnresolved,
    StartNotDelivered,
    StaleSelection,
    TerminalDeliveryEvidenceReason,
)
from provider_core.job_feed import DiscoveredJob
from provider_core.job_input import RESPONSE_SCHEMA, INPUT_SCHEMA, FeedInputFacts, VerifiedJobInput
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_event_logging as _event_logging
import magnet_provider.provider_events as _events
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
            "input_schema_id": INPUT_SCHEMA,
            "job_ref": JOB_REF,
            "schema_id": RESPONSE_SCHEMA,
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
            "schema_id": "nmr.provider.execution_attempt_start_response.v1",
            "started_at": "2026-07-13T12:34:56.123456Z",
            "state": state,
        }
    )


def _progress_response(*, phase: str, condition_code: str | None) -> bytes:
    return canonical_json_bytes({
        "condition_code": condition_code,
        "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
        "phase": phase,
        "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
        "updated_at": "2026-07-13T12:34:58Z",
    })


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
            "schema_id": "nmr.provider.execution_attempt_read_response.v1",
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
) -> DiscoveredJob:
    return DiscoveredJob(
        input=FeedInputFacts(
            job_ref=JOB_REF,
            input_schema_id=INPUT_SCHEMA,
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
            tuple[bytes | HttpResponse, ...] | None
        ) = None,
        start_outcomes: tuple[bytes | HttpResponse, ...] | None = None,
        complete_outcomes: tuple[bytes | HttpResponse, ...] | None = None,
        fail_outcomes: tuple[bytes | HttpResponse, ...] | None = None,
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
        self.start_commands: list[bytes] = []
        self.progress_commands: list[dict[str, object]] = []
        self.complete_commands: list[PreparedAttemptComplete] = []
        self.fail_commands: list[PreparedAttemptFail] = []
        self.attempt_reads: list[str] = []

    @property
    def start_command(self) -> bytes | None:
        return self.start_commands[-1] if self.start_commands else None

    @property
    def complete_command(self) -> PreparedAttemptComplete | None:
        return self.complete_commands[-1] if self.complete_commands else None

    @property
    def fail_command(self) -> PreparedAttemptFail | None:
        return self.fail_commands[-1] if self.fail_commands else None

    async def input_response(
        self,
        *,
        job_ref: str,
        analysis_kind_ref: str,
    ) -> bytes | HttpResponse:
        delivery_index = self._calls.count("input.read")
        if (
            delivery_index >= len(self._input_read_outcomes)
            or job_ref != JOB_REF
            or analysis_kind_ref != ANALYSIS_KIND_REF
        ):
            raise AssertionError("unexpected input read")
        self._calls.append("input.read")
        return self._input_read_outcomes[delivery_index]

    async def start_response(self, body):
        index = len(self.start_commands)
        if index >= len(self._start_outcomes) or type(body) is not bytes:
            raise AssertionError("Unexpected START request")
        self._calls.append("attempt.start")
        self.start_commands.append(body)
        return self._start_outcomes[index]

    async def read_response(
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

    async def progress_response(
        self, *, phase: str, condition_code: str | None,
    ) -> object:
        self._calls.append(f"attempt.progress:{phase}")
        self.progress_commands.append({
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "phase": phase,
            "condition_code": condition_code,
        })
        if self._progress_outcomes is not None:
            outcome = self._progress_outcomes[len(self.progress_commands) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return _progress_response(phase=phase, condition_code=condition_code)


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


async def _reject_unexpected_start_retry(_minimum_delay_seconds=None) -> bool:
    raise AssertionError("Attempt start retry was not expected")


async def _wait_until_observation_is_cancelled() -> bool:
    await asyncio.Future()
    raise AssertionError("unreachable")


class _HandoffScript:
    admission_paused = False

    def __init__(self, provider):
        self.provider = provider

    async def submit(self, command, *, job_ref, provider_attempt_key, wait_before_retry):
        complete = type(command) is PreparedAttemptComplete
        self.provider._calls.append("handoff.complete" if complete else "handoff.fail")
        commands = self.provider.complete_commands if complete else self.provider.fail_commands
        commands.append(command)
        return TerminalHandoffAccepted(
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=command.execution_attempt_ref,
            terminal_command_sha256="sha256:" + sha256(command.canonical_body).hexdigest(),
            operation="complete" if complete else "fail",
        )


async def _run_one(
    selection: DiscoveredJob,
    *,
    implementation_ref: str = "e01",
    authority: RunAuthority,
    provider_client: _ProtocolScript,
    analysis_processor: ProviderAnalysisProcessor,
    terminal_handoff: _HandoffScript | None = None,
    wait_before_admission: Callable[[], Awaitable[bool]] = _reject_unexpected_start_retry,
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
        intake_api=_intake_api(provider_client),
        observation_api=_attempt_api(provider_client, role="observation"),
        progress_api=_attempt_api(provider_client, role="progress"),
        terminal_handoff=(_HandoffScript(provider_client) if terminal_handoff is None else terminal_handoff),
        wait_before_admission=wait_before_admission,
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

    async def test_intake_pause_during_readiness_gates_first_start(self):
        for resume in (False, True):
            with self.subTest(resume=resume):
                calls = []
                client = _ProtocolScript(calls)
                handoff = _HandoffScript(client)

                class Processor(_AnalysisScript):
                    async def ensure_ready(self):
                        handoff.admission_paused = True
                        return True

                processor = Processor(calls, AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT))

                async def admit():
                    self.assertEqual(client.start_commands, [])
                    self.assertEqual(processor.requests, [])
                    handoff.admission_paused = not resume
                    return resume

                result = await _run_one(
                    _selection(), authority=_authority(), provider_client=client,
                    analysis_processor=processor, terminal_handoff=handoff,
                    wait_before_admission=admit,
                )
                self.assertIs(type(result), TerminalHandoffAccepted if resume else StartNotDelivered)
                self.assertEqual(len(client.start_commands), int(resume))
                self.assertEqual(len(processor.requests), int(resume))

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
                _api_http_response(401, retry_after=b"120"),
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
        self.assertEqual(result.retry_after_seconds, 120)
        self.assertEqual(calls, ["input.read", "attempt.start"])
        self.assertEqual(processor.requests, [])

    async def test_uncertain_start_replays_exact_command_without_running_science(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                _api_http_response(503, retry_after=b"120"),
                _start_response(replayed=True),
            ),
        )
        processor = _AnalysisScript(
            calls,
            ClassifiedAnalysisFailure(FAILURE_KIND, FAILURE_MESSAGE),
        )
        handoff = _HandoffScript(client)

        async def wait_before_start_retry(_minimum_delay_seconds):
            self.assertEqual(_minimum_delay_seconds, 120)
            self.assertTrue(client.intake_retired)
            handoff.admission_paused = True
            return True

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
            terminal_handoff=handoff,
            wait_before_start_retry=wait_before_start_retry,
        )

        self.assertIs(type(result), ExistingInProgress)
        self.assertIs(client.start_commands[0], client.start_commands[1])
        self.assertEqual(calls, ["input.read", "attempt.start", "attempt.start"])
        self.assertEqual(processor.requests, [])

    async def test_uncertain_start_replayed_terminal_does_not_run_analysis(
        self,
    ) -> None:
        for state, disposition in (
            ("succeeded", "succeeded"),
            ("failed", "failed"),
            ("expired", "expired"),
        ):
            with self.subTest(state=state):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(
                        _api_http_response(503),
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
                self.assertEqual(result.start_receipt.state, disposition)
                self.assertIs(client.start_commands[0], client.start_commands[1])
                self.assertEqual(calls, ["input.read", "attempt.start", "attempt.start"])
                self.assertEqual(processor.requests, [])

    async def test_terminal_start_never_runs_science_without_a_replay_flag(self):
        for state in ("succeeded", "failed", "expired"):
            with self.subTest(state=state):
                calls = []
                client = _ProtocolScript(calls, start_outcomes=(
                    _start_response(state=state, replayed=False),
                ))
                processor = _AnalysisScript(calls, AnalysisIndeterminate())
                result = await _run_one(
                    _selection(), authority=_authority(), provider_client=client,
                    analysis_processor=processor,
                )
                self.assertIs(type(result), ExistingTerminal)
                self.assertEqual(processor.requests, [])
                self.assertEqual(calls, ["input.read", "attempt.start"])

    async def test_job_attempt_limit_skips_only_this_job_and_preserves_prior_uncertainty(self):
        for earlier_unanswered_send in (False, True):
            with self.subTest(earlier_unanswered_send=earlier_unanswered_send):
                calls = []
                limit = _api_http_response(409, problem_code="job_provider_attempt_limit_reached")
                script = (_api_http_response(503), limit) if earlier_unanswered_send else (limit,)
                client = _ProtocolScript(calls, start_outcomes=script)
                processor = _AnalysisScript(calls, AnalysisIndeterminate())
                result = await _run_one(
                    _selection(), authority=_authority(), provider_client=client,
                    analysis_processor=processor, wait_before_start_retry=AsyncMock(return_value=True),
                )
                self.assertIs(type(result), StartCommitUnresolved if earlier_unanswered_send else SelectionNotAdmitted)
                self.assertEqual(calls, ["input.read"] + ["attempt.start"] * len(script))
                self.assertEqual(processor.requests, [])

    async def test_uncertain_start_conflict_is_not_replay_success(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                _api_http_response(503),
                _api_http_response(409),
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
                _api_http_response(503),
                _api_http_response(404),
            ),
        )

        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=_AnalysisScript(calls, AnalysisIndeterminate()),
            wait_before_start_retry=AsyncMock(return_value=True),
        )

        self.assertIs(type(result), StartCommitUnresolved)
        self.assertIs(client.start_commands[0], client.start_commands[1])

    async def test_uncertain_start_stops_after_one_exact_replay(
        self,
    ) -> None:
        for second_response in (_api_http_response(401), _api_http_response(503, retry_after=b"120")):
            with self.subTest(second_status=second_response.status):
                calls: list[str] = []
                client = _ProtocolScript(
                    calls,
                    start_outcomes=(
                        _api_http_response(503, retry_after=b"0"),
                        second_response,
                    ),
                )
                wait_before_start_retry = AsyncMock(return_value=True)

                result = await _run_one(
                    _selection(),
                    authority=_authority(),
                    provider_client=client,
                    analysis_processor=_AnalysisScript(
                        calls,
                        AnalysisIndeterminate(),
                    ),
                    wait_before_start_retry=wait_before_start_retry,
                )

                self.assertIs(type(result), StartCommitUnresolved)
                self.assertEqual(result.retry_after_seconds, 120 if second_response.status == 503 else None)
                self.assertEqual(len(client.start_commands), 2)
                self.assertIs(client.start_commands[0], client.start_commands[1])
                wait_before_start_retry.assert_awaited_once_with(None)

    async def test_authoritative_start_outcomes_close_without_analysis(self) -> None:
        cases = (
            _api_http_response(404),
            _api_http_response(409),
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

                if start_outcome.status == 409:
                    self.assertIs(type(result), StartConflict)
                    self.assertEqual(
                        result.provider_attempt_key,
                        json.loads(client.start_command)["provider_attempt_key"],
                    )
                else:
                    self.assertEqual(result, StartCommitUnresolved())
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)

    async def test_missing_provider_job_closes_as_stale_at_input_read(self) -> None:
        calls: list[str] = []
        client_outcome = _api_http_response(404)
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
        client_outcome = _api_http_response(503, retry_after=b"120")
        client = _ProtocolScript(calls, input_read_outcomes=(client_outcome,))
        processor = _AnalysisScript(calls, AnalysisIndeterminate())
        result = await _run_one(
            _selection(),
            authority=_authority(),
            provider_client=client,
            analysis_processor=processor,
        )

        self.assertIs(type(result), InputReadUnavailable)
        self.assertEqual(result.retry_after_seconds, 120)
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
            ("in_progress", ExistingInProgress, "in_progress"),
            ("succeeded", ExistingTerminal, "succeeded"),
            ("failed", ExistingTerminal, "failed"),
            ("expired", ExistingTerminal, "expired"),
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
                self.assertEqual(result.start_receipt.state, disposition)
                self.assertEqual(
                    result.start_receipt.execution_attempt_ref,
                    EXECUTION_ATTEMPT_REF,
                )
                self.assertEqual(calls, ["input.read", "attempt.start"])
                self.assertEqual(processor.requests, [])
                self.assertIsNone(client.fail_command)

    async def test_start_response_errors_are_data_free_fatal_faults(self) -> None:
        cases = (
            (
                b"private malformed response",
                "provider_start_failed",
            ),
            (
                _start_response(job_ref="job:other"),
                "provider_start_failed",
            ),
        )
        for start_response, reason in cases:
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
                self.assertIsNone(caught.evidence)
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
                            "observation_api", "progress_api",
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
                _api_http_response(503),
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
                provider_attempt_key=json.loads(client.start_command)["provider_attempt_key"],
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
                provider_attempt_key=json.loads(client.start_command)["provider_attempt_key"],
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
        self.assertEqual(processor.requests, [])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)

    async def test_authoritative_terminal_observation_is_a_state_contradiction(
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
            "attempt_state_contradiction:attempt_succeeded_job_open",
        )
        self.assertEqual(
            raised.exception.evidence,
            AttemptStateContradiction(
                provider_attempt_key=json.loads(client.start_commands[0])["provider_attempt_key"],
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                attempt_state="succeeded",
                job_state="open",
            ),
        )
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(
            _structured_event_facts(next(
                record.getMessage() for record in logs.records
                if "provider_event='attempt_observation_failed'" in record.getMessage()
            )),
            {
                "provider_event": "attempt_observation_failed",
                "provider_attempt_key": json.loads(client.start_commands[
                    0
                ])["provider_attempt_key"],
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "exc.reason": "attempt_succeeded_job_open",
            },
        )

    async def test_missing_fresh_attempt_is_a_state_contradiction(self) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(_api_http_response(404),),
        )

        with self.assertRaises(FatalRunError) as raised:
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
            "attempt_state_contradiction:attempt_not_found",
        )
        self.assertEqual(
            raised.exception.evidence,
            AttemptStateContradiction(
                provider_attempt_key=json.loads(client.start_commands[0])["provider_attempt_key"],
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            ),
        )
        self.assertNotIn("analysis.process", calls)

    async def test_attempt_that_disappears_during_analysis_is_a_state_contradiction(
        self,
    ) -> None:
        calls: list[str] = []
        processor = _BlockingAnalysisScript(calls)

        async def observe_now() -> bool:
            await processor.entered.wait()
            return True

        client = _ProtocolScript(
            calls,
            attempt_read_outcomes=(
                _attempt_read_response(),
                _api_http_response(404),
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
                analysis_processor=processor,
                wait_before_attempt_observation=observe_now,
            )

        contradiction = AttemptStateContradiction(
            provider_attempt_key=json.loads(client.start_commands[0])["provider_attempt_key"],
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
        )
        self.assertEqual(
            raised.exception.reason,
            "attempt_state_contradiction:attempt_not_found",
        )
        self.assertEqual(raised.exception.evidence, contradiction)
        self.assertTrue(processor.joined.is_set())
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)
        self.assertEqual(
            _structured_event_facts(next(
                record.getMessage() for record in logs.records
                if "provider_event='attempt_observation_failed'" in record.getMessage()
            )),
            {
                "provider_event": "attempt_observation_failed",
                "provider_attempt_key": contradiction.provider_attempt_key,
                "execution_attempt_ref": contradiction.execution_attempt_ref,
                "exc.reason": contradiction.reason,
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
                _api_http_response(503),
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
            _structured_event_facts(next(
                record.getMessage() for record in logs.records
                if "provider_event='attempt_observation_failed'" in record.getMessage()
            )),
            {
                "provider_event": "attempt_observation_failed",
                "provider_attempt_key": json.loads(client.start_commands[
                    0
                ])["provider_attempt_key"],
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "exc.reason": "unavailable_too_long",
            },
        )

    async def test_unavailable_analysis_retries_inside_one_started_attempt(self) -> None:
        from pathlib import Path
        import ssl
        from types import SimpleNamespace
        from provider_core.api_config import HttpsSettings
        from provider_core.chat import ChatEndpointSpec
        from magnet_provider.interpreter import InterpreterUnavailable, interpret
        from magnet_provider.openai_chat_interpreter import (
            OpenAIChatCallPolicy, OpenAIChatEndpointSpec, bind_openai_chat_endpoints,
        )

        calls: list[str] = []
        client = _ProtocolScript(calls, attempt_read_outcomes=(_attempt_read_response(),))
        self_test = self

        class Transport:
            retirement_confirmed = True
            last_failure = None

            def __init__(self):
                self.owner = None
                self.sends = 0

            async def exchange(self, _request, *, maximum_bytes, owner):
                self_test.assertTrue(self.owner is None or owner is self.owner)
                self.owner = owner
                self_test.assertTrue(self.retirement_confirmed)
                self.sends += 1
                self.retirement_confirmed = False
                if self.sends == 1:
                    calls.append("chat.503")
                    return HttpResponse(503, (), b'{"error":{"message":"private busy reply"}}')
                self_test.assertEqual(calls.count("analysis.retry_wait"), 1)
                calls.append("chat.success")
                return HttpResponse(200, (), json.dumps({"choices": [{
                    "finish_reason": "tool_calls", "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [{"id": "fixture-call", "type": "function", "function": {
                            "name": "submit_interpretation",
                            "arguments": json.dumps({"value": {"accepted": True}, "verbosity": "medium"}),
                        }}],
                    },
                }]}).encode())

            async def retire(self, *, owner):
                self_test.assertIs(owner, self.owner)
                self.retirement_confirmed = True

        transport = Transport()
        policy = OpenAIChatCallPolicy(request_timeout_seconds=1, turn_timeout_seconds=3)
        spec = OpenAIChatEndpointSpec(
            endpoint=ChatEndpointSpec(
                configuration_id="fixture", model="fixture-model",
                url="https://fixture.invalid/v1/chat/completions",
                api_key="fixture-only", reasoning_effort=None,
            ),
            http=HttpsSettings(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), 1, 5),
        )
        with patch.object(HttpsSettings, "new_transport", return_value=transport):
            endpoints = bind_openai_chat_endpoints(
                (spec,), policy,
                submit_interpretation_description="Submit the fixture value.",
                submit_interpretation_value_schema={"type": "object"},
                report_input_problem_description="Explain rejected input.",
            )

        class RecoveringProcessor(_AnalysisScript):
            async def process(self, request, /, *, progress):
                calls.append("analysis.process")
                self.requests.append(request)
                self.progress_reporters.append(progress)
                await progress.report(AttemptProgressPhase.PREPARING)
                try:
                    interpretation = await interpret(
                        source_text=request.job_input.specification_text,
                        capability=SimpleNamespace(
                            interpreter_prompt_path=Path("/fixture"),
                            construct_interpretation=lambda value: value,
                        ),
                        endpoints=endpoints.endpoints,
                        interpretation_timeout_seconds=5,
                        report_endpoint_failure=ProviderEventLogging.load().emit,
                    )
                except InterpreterUnavailable as error:
                    self_test.assertEqual(error.reason.value, "endpoints_exhausted")
                    return AnalysisUnavailable("interpreter_endpoints_exhausted")
                self_test.assertEqual(interpretation.value, {"accepted": True})
                calls.append("science.execute")
                return AnalysisSucceeded(RESULT_SCHEMA_ID, CANONICAL_RESULT)

        async def retry() -> bool:
            self.assertEqual(transport.sends, 1)
            self.assertTrue(transport.retirement_confirmed)
            self.assertEqual(calls.count("science.execute"), 0)
            calls.append("analysis.retry_wait")
            return True

        processor = RecoveringProcessor(calls, AnalysisIndeterminate())
        try:
            with patch("magnet_provider.interpreter._read_prompt", return_value="fixture prompt"):
                result = await _run_one(
                    _selection(), authority=_authority(), provider_client=client,
                    analysis_processor=processor, wait_before_analysis_retry=retry,
                )
        finally:
            await endpoints.retire()

        self.assertIs(type(result), TerminalHandoffAccepted)
        self.assertEqual(calls.count("attempt.start"), 1)
        self.assertEqual(calls.count("analysis.process"), 2)
        self.assertEqual(transport.sends, 2)
        self.assertEqual(calls.count("analysis.retry_wait"), 1)
        self.assertLess(calls.index("analysis.retry_wait"), calls.index("chat.success"))
        self.assertEqual(calls.count("science.execute"), 1)
        self.assertEqual(calls.count("handoff.complete"), 1)
        self.assertEqual(client.fail_commands, [])
        self.assertEqual(len(client.progress_commands), 3)

    async def test_unavailability_before_preparing_is_a_process_fault(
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
        self.assertIsNone(raised.exception.evidence)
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
        self.assertIsNone(caught.exception.evidence)
        self.assertEqual(logs.records[-1].levelname, "ERROR")
        self.assertEqual(
            _structured_event_facts(logs.records[-1].getMessage()),
            {
                "provider_event": "analysis_retry_boundary_violation",
                "provider_attempt_key": json.loads(client.start_commands[
                    0
                ])["provider_attempt_key"],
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

        self.assertIs(type(result), TerminalHandoffAccepted)
        self.assertEqual(
            calls,
            [
                "input.read",
                "attempt.start",
                "analysis.process",
                "attempt.progress:preparing",
                "attempt.progress:running",
                "handoff.complete",
            ],
        )
        self.assertEqual(
            [command["execution_attempt_ref"] for command in client.progress_commands],
            [EXECUTION_ATTEMPT_REF, EXECUTION_ATTEMPT_REF],
        )
        self.assertEqual(
            [command["condition_code"] for command in client.progress_commands],
            [None, None],
        )
        messages = [record.getMessage() for record in logs.records]
        expected_attempt_key = json.loads(client.start_commands[0])["provider_attempt_key"]
        event_facts = [_structured_event_facts(message) for message in messages]
        self.assertEqual(
            [facts["provider_event"] for facts in event_facts],
            [
                "attempt_started",
                "progress_confirmed",
                "progress_confirmed",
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


class RunOneAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    """Prove scientific outcome authorization and terminal-command choice."""

    async def test_indeterminate_analysis_leaves_attempt_unresolved(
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

        self.assertIs(type(result), AttemptRecoveryPending)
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
        client = _ProtocolScript(calls)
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
            ["input.read", "attempt.start", "analysis.process", "handoff.fail"],
        )
        expected_attempt_key = provider_attempt_key(
            provider_ref=PROVIDER_REF,
            run_generation_fingerprint=generation_fingerprint,
            job_ref=JOB_REF,
            input_fingerprint=INPUT_FINGERPRINT,
        )
        self.assertIsNotNone(client.start_command)
        self.assertEqual(
            json.loads(client.start_command),
            {
                "job_ref": JOB_REF,
                "provider_attempt_key": expected_attempt_key,
                "schema_id": "nmr.provider.execution_attempt_start_request.v1",
            },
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
        self.assertIs(type(result), TerminalHandoffAccepted)
        self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(result.operation, "fail")
        self.assertEqual(result.terminal_command_sha256, "sha256:" + sha256(client.fail_command.canonical_body).hexdigest())
        messages = [record.getMessage() for record in logs.records]
        self.assertEqual(len(messages), 1)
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
        for message in messages:
            self.assertNotIn(processor_outcome.reported_message, message)
        self.assertFalse(hasattr(result, "failure_code"))
        self.assertFalse(hasattr(result, "failure_message"))

    async def test_unpublished_failure_leaves_attempt_unresolved(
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

        self.assertIs(type(result), AttemptRecoveryPending)
        self.assertIsNone(client.fail_command)
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(
            _structured_event_facts(logs.records[0].getMessage()),
            {
                "provider_event": "analysis_failure_recovery_pending",
                "provider_attempt_key": json.loads(client.start_commands[
                    0
                ])["provider_attempt_key"],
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
                "handoff.complete",
            ],
        )
        self.assertEqual(
            json.loads(client.start_command)["provider_attempt_key"],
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
        self.assertIs(type(result), TerminalHandoffAccepted)
        self.assertEqual(result.execution_attempt_ref, EXECUTION_ATTEMPT_REF)
        self.assertEqual(result.operation, "complete")
        self.assertEqual(result.provider_attempt_key, json.loads(client.start_command)["provider_attempt_key"])
        self.assertEqual(result.terminal_command_sha256, "sha256:" + sha256(client.complete_command.canonical_body).hexdigest())
        for forbidden in (
            "analysis_result_ref",
            "committed_at",
            "replayed",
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
                self.assertIsNone(caught.exception.evidence)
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
        self.assertIsNone(caught.evidence)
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

    async def test_forwarding_rule_without_reported_message_is_policy_drift(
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
            "analysis_failure_policy_drift",
        )
        self.assertIsNone(client.fail_command)
        self.assertIsNotNone(client.start_command)
        assert client.start_command is not None
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertEqual(
            _structured_event_facts(logs.records[0].getMessage()),
            {
                "provider_event": "analysis_failure_policy_drift",
                "provider_attempt_key": json.loads(client.start_command)["provider_attempt_key"],
                "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
                "failure_kind": FAILURE_KIND,
                "error.reason": "analysis_failure_message_missing",
            },
        )


class RunOneBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_input_retirement_failure_reports_both_causes_and_detaches_input(self):
        calls = []
        client = _ProtocolScript(calls, input_read_outcomes=(
            _api_http_response(500, body=b"private-response-marker"),
        ))
        processor = _AnalysisScript(calls, AnalysisIndeterminate())
        with patch.object(
            _IntakeTransport, "retire",
            AsyncMock(side_effect=PermissionError(13, "private-retirement-marker", "/private/input-path")),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            with self.assertRaises(FatalRunError) as raised:
                await _run_one(
                    _selection(), authority=_authority(), provider_client=client,
                    analysis_processor=processor,
                )
        self.assertEqual(raised.exception.reason, "provider_input_retirement_failed")
        self.assertIsNone(raised.exception.__context__)
        self.assertIsNone(raised.exception.__cause__)
        message = "\n".join(record.getMessage() for record in logs.records)
        self.assertIn('"status": 500', message)
        self.assertIn("request:test", message)
        self.assertIn('"errno": 13', message)
        self.assertNotIn("private-response-marker", message)
        self.assertNotIn("private-retirement-marker", message)
        self.assertNotIn("/private/input-path", message)
        self.assertEqual(calls, ["input.read"])
        self.assertEqual(processor.requests, [])
        trace = raised.exception.__traceback__
        while trace is not None:
            if trace.tb_frame.f_code.co_name == "run_one":
                for name in ("intake_api", "observation_api", "progress_api", "analysis_processor", "selection"):
                    self.assertNotIn(name, trace.tb_frame.f_locals)
            trace = trace.tb_next

    """Prove the public controller boundary retains only reviewed evidence."""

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

    async def test_runner_retirement_failure_is_failed_stop_at_controller(self):
        import socket
        import threading
        from provider_core.runner_protocol import LifecycleRejected
        from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
        import tempfile
        from pathlib import Path
        from provider_core.runner import LOCK_NAME
        from magnet_provider import native_runner_boot_owner as native_owner
        from magnet_provider.native_runner_boot_owner import NativeRunnerBootOwner
        from magnet_runner_contracts.runner_g_01_nmr_forward import session
        from magnet_provider_bindings.g_01_nmr_forward.runner import Runner

        for cancel_owner in (False, True):
            with self.subTest(cancel_owner=cancel_owner):
                calls = []

                class NativeSession:
                    control_connected = True

                    def __init__(self):
                        self.science = None
                        self.control_connected = False
                        self.entered, self.release = threading.Event(), threading.Event()
                        self.retire_calls = self.close_calls = 0

                    def connect(self, *, deadline):
                        self.control_connected = True

                    def request_stop(self):
                        pass

                    def retire(self):
                        self.retire_calls += 1
                        self.entered.set()
                        if not self.release.wait(2):
                            raise AssertionError("Fixture did not release native retirement")
                        raise LifecycleRejected(
                            "Native child stopped but scratch cleanup remains unconfirmed.",
                            returncode=-9, scratch_released=False,
                        ) from PermissionError(13, "private runner retirement marker", "/private/runner")

                    def close(self):
                        self.close_calls += 1
                        raise AssertionError("Unconfirmed native ownership was discarded")

                native = NativeSession()
                connection, peer = socket.socketpair()
                native.science = connection
                session.send_document(peer, {"schema_id": session.READY_SCHEMA_ID})
                peer.setblocking(False)
                directory = tempfile.TemporaryDirectory(prefix="g01-receiver-")
                self.addCleanup(directory.cleanup)
                (Path(directory.name) / LOCK_NAME).touch(mode=0o600)
                constructor = patch.object(native_owner, "LifecycleSession", return_value=native)
                opened = constructor.start()
                self.addCleanup(constructor.stop)
                owner = NativeRunnerBootOwner(
                    resource_key="fixture G01 runner", socket_path=str(Path(directory.name) / "runner.sock"),
                    role="g_01_nmr_forward", startup_timeout=1,
                    maximum_frame_bytes=session.MAX_FRAME_BYTES, validate_ready=session.validate_ready_document,
                    build_runner=lambda stream: Runner(stream, request_timeout=5),
                )
                await owner.ensure_ready()

                class Processor(_AnalysisScript):
                    async def process(self, request, /, *, progress):
                        self.requests.append(request)
                        return await owner.use(lambda runner: runner.predict(
                            ForwardInput("CCO", "CDCl3", "CDCl3"),
                        ))

                async def observe_after_scientific_send():
                    self.assertTrue(await asyncio.get_running_loop().sock_recv(peer, 1))
                    return True

                client = _ProtocolScript(calls, attempt_read_outcomes=(
                    _attempt_read_response(), _attempt_read_response(job_state="cancelled"),
                ))
                operation = asyncio.create_task(_run_one(
                    _selection(), authority=_authority(), provider_client=client,
                    analysis_processor=Processor(calls, AnalysisIndeterminate()),
                    wait_before_attempt_observation=observe_after_scientific_send,
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(native.entered.wait, 1))
                    if cancel_owner:
                        operation.cancel()
                        await asyncio.sleep(0)
                    native.release.set()
                    if cancel_owner:
                        with self.assertRaises(asyncio.CancelledError):
                            await operation
                        self.assertTrue(operation.cancelled())
                    else:
                        with self.assertRaises(FatalRunError) as raised:
                            await operation
                        self.assertEqual(
                            raised.exception.reason, "attempt_observation_failed:analysis_stop_failed",
                        )
                        self.assertNotIn("private", str(raised.exception))
                    self.assertEqual(calls.count("attempt.start"), 1)
                    self.assertEqual(client.complete_commands, [])
                    self.assertEqual(client.fail_commands, [])
                    self.assertEqual(native.close_calls, 0)
                    with self.assertRaises(RuntimeError):
                        await owner.ensure_ready()
                    opened.assert_called_once()
                finally:
                    native.release.set()
                    if not operation.done():
                        operation.cancel()
                        await asyncio.gather(operation, return_exceptions=True)
                    with self.assertRaises(RuntimeError):
                        await owner.aclose()
                    peer.close()
                    connection.close()
                self.assertEqual(native.retire_calls, 1)

    async def test_cancellation_cleanup_failure_sends_no_terminal_mutation(self) -> None:
        from pathlib import Path
        import ssl
        from types import SimpleNamespace
        from provider_core.api_config import HttpsSettings
        from provider_core.chat import ChatEndpointSpec
        from provider_core.transport import ExchangeFailed
        from magnet_provider.interpreter import InterpreterRetirementError, interpret
        from magnet_provider.openai_chat_interpreter import (
            OpenAIChatCallPolicy, OpenAIChatEndpointSpec, bind_openai_chat_endpoints,
        )

        # The same failed child-stop boundary must remain fatal without an
        # owner interruption, and preserve cancellation when its owner stops.
        for cancel_owner in (False, True):
            with self.subTest(cancel_owner=cancel_owner):
                calls: list[str] = []

                class Transport:
                    retirement_confirmed = False
                    last_failure = None

                    def __init__(self):
                        self.entered, self.retiring, self.release = (
                            asyncio.Event(), asyncio.Event(), asyncio.Event()
                        )
                        self.owner = None
                        self.exchanges = 0

                    async def exchange(self, _request, *, maximum_bytes, owner):
                        self.owner = owner
                        self.exchanges += 1
                        self.entered.set()
                        await asyncio.Future()

                    async def retire(self, *, owner):
                        if owner is not self.owner:
                            raise AssertionError("Chat retirement changed its exchange owner")
                        self.retiring.set()
                        await self.release.wait()
                        raise ExchangeFailed(
                            "Fixture chat retirement failed",
                            primary=PermissionError(13, "private-retirement-marker", "/private/chat-path"),
                        )

                transport = Transport()
                policy = OpenAIChatCallPolicy(request_timeout_seconds=10, turn_timeout_seconds=20)
                spec = OpenAIChatEndpointSpec(
                    endpoint=ChatEndpointSpec(
                        configuration_id="fixture", model="fixture-model",
                        url="https://fixture.invalid/v1/chat/completions",
                        api_key="private-chat-key", reasoning_effort=None,
                    ),
                    http=HttpsSettings(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT), 10, 5),
                )
                with patch.object(HttpsSettings, "new_transport", return_value=transport):
                    endpoints = bind_openai_chat_endpoints(
                        (spec,), policy,
                        submit_interpretation_description="Submit the fixture value.",
                        submit_interpretation_value_schema={"type": "object"},
                        report_input_problem_description="Explain rejected input.",
                    )

                class ChatProcessor(_AnalysisScript):
                    def __init__(self):
                        super().__init__(calls, AnalysisIndeterminate())
                        self.joined = asyncio.Event()
                        self.stop_error = None

                    async def process(self, request, /, *, progress):
                        self.requests.append(request)
                        try:
                            await interpret(
                                source_text="private-source-marker",
                                capability=SimpleNamespace(
                                    interpreter_prompt_path=Path("/fixture"),
                                    construct_interpretation=lambda value: value,
                                ),
                                endpoints=endpoints.endpoints,
                                interpretation_timeout_seconds=20,
                                report_endpoint_failure=ProviderEventLogging.load().emit,
                            )
                            raise AssertionError("A cancelled interpretation returned a result")
                        except BaseException as error:
                            self.stop_error = error
                            raise
                        finally:
                            self.joined.set()

                processor = ChatProcessor()

                async def observe_now():
                    await transport.entered.wait()
                    return True

                client = _ProtocolScript(calls, attempt_read_outcomes=(
                    _attempt_read_response(), _attempt_read_response(job_state="cancelled"),
                ))
                with patch("magnet_provider.interpreter._read_prompt", return_value="fixture prompt"), self.assertLogs(
                    "magnet_provider", level="WARNING",
                ) as logs:
                    operation = asyncio.create_task(_run_one(
                        _selection(), authority=_authority(), provider_client=client,
                        analysis_processor=processor, wait_before_attempt_observation=observe_now,
                    ))
                    await asyncio.wait_for(transport.retiring.wait(), 1)
                    if cancel_owner:
                        operation.cancel()
                        await asyncio.sleep(0)
                    transport.release.set()
                    if cancel_owner:
                        with self.assertRaises(asyncio.CancelledError):
                            await operation
                        self.assertTrue(operation.cancelled())
                    else:
                        with self.assertRaises(FatalRunError) as raised:
                            await operation
                        self.assertEqual(raised.exception.reason, "attempt_observation_failed:analysis_stop_failed")
                        self.assertIsNone(raised.exception.evidence)
                        self.assertIsNone(raised.exception.__context__)
                self.assertTrue(processor.joined.is_set())
                self.assertIs(type(processor.stop_error), InterpreterRetirementError)
                self.assertEqual(transport.exchanges, 1)
                self.assertFalse(transport.retirement_confirmed)
                self.assertIsNone(client.complete_command)
                self.assertIsNone(client.fail_command)
                rendered = "\n".join(record.getMessage() for record in logs.records)
                self.assertIn("retirement_unconfirmed", rendered)
                self.assertIn('"errno": 13', rendered)
                for private in ("private-source-marker", "private-retirement-marker", "/private/chat-path", "private-chat-key"):
                    self.assertNotIn(private, rendered)
                with self.assertRaises(BaseExceptionGroup):
                    await endpoints.retire()

    async def test_start_exception_is_a_data_free_fatal_fault(self) -> None:
        calls: list[str] = []

        class FailingStartClient(_ProtocolScript):
            async def start_response(
                self,
                command: bytes,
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
        self.assertIsNone(caught.evidence)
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
                    "observation_api", "progress_api",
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

    async def test_start_retry_control_failure_is_fatal_without_reconciliation(
        self,
    ) -> None:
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
                        _api_http_response(503),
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
                self.assertIsNone(raised.exception.evidence)
                self.assertNotIn("private", str(raised.exception))

        cancelled = AsyncMock(side_effect=asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await _run_one(
                _selection(),
                authority=_authority(),
                provider_client=_ProtocolScript(
                    [],
                    start_outcomes=(
                        _api_http_response(503),
                    ),
                ),
                analysis_processor=_AnalysisScript([], AnalysisIndeterminate()),
                wait_before_start_retry=cancelled,
            )

    async def test_start_protocol_failure_is_fatal_without_reconciliation(
        self,
    ) -> None:
        calls: list[str] = []
        client = _ProtocolScript(
            calls,
            start_outcomes=(
                _api_http_response(403),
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
            "provider_start_failed",
        )
        self.assertIsNone(caught.evidence)
        self.assertIsNone(caught.__cause__)
        self.assertIsNone(caught.__context__)
        self.assertEqual(calls, ["input.read", "attempt.start"])

    async def test_input_read_exception_is_a_data_free_fatal_fault(self) -> None:
        calls: list[str] = []

        class FailingInputReadClient(_ProtocolScript):
            async def input_response(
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
        self.assertIsNone(caught.evidence)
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
                for name in ("analysis_processor", "observation_api", "progress_api"):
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
                "provider_input_read_failed",
            ),
            (object(), "provider_input_read_failed"),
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
                self.assertIsNone(caught.evidence)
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
                            "observation_api", "progress_api",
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

    async def test_processor_exception_retains_no_private_diagnostic(self) -> None:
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
        self.assertIsNone(caught.evidence)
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
                    "observation_api", "progress_api",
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
        self.assertIsNone(caught.exception.evidence)
        assert client.start_command is not None
        self.assertEqual(
            _structured_event_facts(logs.records[-1].getMessage()),
            {
                "provider_event": "analysis_outcome_invalid",
                "request.provider_attempt_key": (
                    json.loads(client.start_command)["provider_attempt_key"]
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
            repr(caught.exception.evidence),
        )
        self.assertNotIn("private", "\n".join(logs.output))
        self.assertEqual(calls, ["input.read", "attempt.start", "analysis.process"])
        self.assertIsNone(client.complete_command)
        self.assertIsNone(client.fail_command)



class _IntakeTransport:
    retirement_confirmed = True
    pending_owner = None
    last_failure = None

    def __init__(self, script):
        self.script = script
        self.owner = None

    async def exchange(self, request, *, maximum_bytes, owner):
        if self.owner is not None and self.owner is not owner:
            raise AssertionError("Intake exchange changed owner")
        self.owner = owner
        self.script.intake_retired = False
        if request.url.raw_path == b"/provider/v1/jobs/job:one/input?analysis_kind_ref=mol_from_1h_peaks":
            result = await self.script.input_response(job_ref=JOB_REF, analysis_kind_ref=ANALYSIS_KIND_REF)
        elif request.method == "POST" and request.url.path == "/provider/v1/execution-attempts/start":
            result = await self.script.start_response(request.content)
        else:
            raise AssertionError("Unexpected intake request target")
        return result if type(result) is HttpResponse else _api_http_response(200, body=result)

    async def retire(self, *, owner):
        if owner is not self.owner:
            raise AssertionError("Intake retirement changed exchange owner")
        self.script.intake_retired = True


def _intake_api(script):
    return ProviderAPI(
        SigningIdentity("https://nmr.example", "credential:provider:one", Ed25519PrivateKey.generate()),
        _IntakeTransport(script), expected_topology="dev-local",
    )


class _AttemptTransport:
    retirement_confirmed = True
    pending_owner = None
    last_failure = None

    def __init__(self, script, role):
        self.script = script
        self.role = role
        self.api = None

    async def exchange(self, request, *, maximum_bytes, owner):
        if owner is not self.api:
            raise AssertionError("Attempt exchange changed API owner")
        path = "/provider/v1/execution-attempts/" + EXECUTION_ATTEMPT_REF
        self.pending_owner = owner
        self.retirement_confirmed = False
        if request.method == "GET" and request.url.path == path:
            result = await self.script.read_response(EXECUTION_ATTEMPT_REF)
        elif self.role == "progress" and request.method == "PUT" and request.url.path == path + "/progress":
            body = json.loads(request.content)
            if set(body) != {"schema_id", "phase", "condition_code"} or body["schema_id"] != "nmr.provider.execution_attempt_progress_request.v1":
                raise AssertionError("Unexpected progress request body")
            result = await self.script.progress_response(
                phase=body["phase"], condition_code=body["condition_code"],
            )
        else:
            raise AssertionError("Unexpected Attempt request target")
        response = result if type(result) is HttpResponse else _api_http_response(200, body=result)
        if response.status == 200:
            self.retirement_confirmed = True
            self.pending_owner = None
        return response

    async def retire(self, *, owner):
        if owner is not self.api:
            raise AssertionError("Attempt retirement changed API owner")
        self.retirement_confirmed = True
        self.pending_owner = None


def _attempt_api(script, *, role):
    transport = _AttemptTransport(script, role)
    api = ProviderAPI(
        SigningIdentity("https://nmr.example", "credential:provider:one", Ed25519PrivateKey.generate()),
        transport, expected_topology="dev-local",
    )
    transport.api = api
    return api


def _api_http_response(status, *, body=b"", retry_after=None, problem_code=None):
    headers = ((b"nmr-api-topology", b"dev-local"), (b"cache-control", b"no-store"),
               (b"content-type", b"application/json" if status == 200 else b"application/problem+json"), (b"x-request-id", b"request:test"))
    if status in (401, 404, 409):
        kind, title, default_code = {
            401: ("authentication-failed", "Request authentication failed", "authentication_window_closed"),
            404: ("not-found", "Resource not found", "resource_not_found"),
            409: ("operation-conflict", "Operation conflict", "provider_attempt_key_conflict"),
        }[status]
        headers = tuple((name, b"application/problem+json" if name == b"content-type" else value) for name, value in headers)
        body = canonical_json_bytes({
            "instance": "urn:nmr-api:request:request%3Atest", "request_id": "request:test",
            "status": status, "title": title, "type": "urn:nmr-api:problem:" + kind,
            "code": default_code if problem_code is None else problem_code,
            "detail": "The signed request was rejected.",
        })
    if retry_after is not None:
        headers += ((b"retry-after", retry_after),)
    return HttpResponse(status, headers, body)


if __name__ == "__main__":
    unittest.main()
