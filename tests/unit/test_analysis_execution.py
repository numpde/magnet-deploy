"""Proof of processor execution and retry ownership."""

from __future__ import annotations

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

import asyncio
import ast
import logging
import unittest
from hashlib import sha256
from unittest.mock import AsyncMock

import magnet_provider.analysis_execution as _analysis_execution
import magnet_provider.analysis_contract as _analysis_contract
from provider_core.job_input import VerifiedJobInput
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_event_logging as _event_logging
import magnet_provider.provider_events as _events
from provider_core.api import ProviderAPI
from provider_core.signing import SigningIdentity
from provider_core.transport import HttpResponse
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from magnet_provider.attempt_observation import JobCancellationObserved
import json

_PROVIDER_ATTEMPT_KEY = "provider:attempt:analysis-exec"
_ANALYSIS_KIND_REF = "embedded_fixture"
_EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "1" * 64
_IMPLEMENTATION_REF = "e01"
_RESULT_SCHEMA_ID = "test.provider.analysis_result.v1"
_CANONICAL_RESULT = canonical_json_bytes({"result": "value"})


def _capturing_event_logging(messages: list[str]) -> ProviderEventLogging:
    return ProviderEventLogging(
        _destinations={
            event_type: messages.append
            for event_type in _event_logging._DEFAULT_EVENT_LEVELS
        }
    )


def _analysis_request() -> _analysis_contract.AnalysisRequest:
    exact = b"public text"
    return _analysis_contract.AnalysisRequest(
        provider_attempt_key=_PROVIDER_ATTEMPT_KEY,
        job_input=VerifiedJobInput(
            identity=FeedInputFacts(
                job_ref="job:analysis-exec",
                input_schema_id=INPUT_SCHEMA,
                input_fingerprint="sha256:" + sha256(exact).hexdigest(),
                input_byte_length=len(exact),
            ),
            specification_bytes="public text".encode("utf-8"),
        ),
    )


def _progress_response(*, phase, condition_code=None, overrides=None):
    payload = {
        "condition_code": condition_code,
        "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
        "phase": phase.value if isinstance(phase, AttemptProgressPhase) else phase,
        "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
        "updated_at": "2026-08-01T00:00:00Z",
    }
    if overrides:
        payload |= overrides
    return canonical_json_bytes(payload)

def _structured_event_facts(message: str) -> dict[str, object]:
    fact_map: dict[str, object] = {}
    for fact in message.split("; "):
        key, _, value = fact.partition("=")
        key = key.strip()
        value = value.strip()
        if not value:
            continue
        if value.startswith("'") and value.endswith("'"):
            try:
                fact_map[key] = ast.literal_eval(value)
                continue
            except Exception:
                pass
        fact_map[key] = value
    return fact_map


_HEADERS = (
    (b"content-type", b"application/json"), (b"cache-control", b"no-store"),
    (b"nmr-api-topology", b"dev-local"), (b"x-request-id", b"request:progress-test"),
)


def _http(status, body=b""):
    headers = _HEADERS if status == 200 else (
        (b"content-type", b"application/problem+json"), *_HEADERS[1:],
    )
    return HttpResponse(status, headers, body)


class _ProgressTransport:
    """Script the SDK transport port; no real network requests occur."""

    retirement_confirmed = True
    last_failure = None
    pending_owner = None

    def __init__(self, calls, outcomes):
        self.calls, self.outcomes = calls, iter(outcomes)
        self.owner = None
        self.read_handler = None
        self.retirements = 0

    async def exchange(self, request, *, owner, **_limits):
        assert owner is self.owner
        if request.method == "GET":
            self.calls.append("attempt.read")
            assert request.url.path == "/provider/v1/execution-attempts/" + _EXECUTION_ATTEMPT_REF
            if self.read_handler is not None:
                return await self.read_handler()
            return _http(200, canonical_json_bytes({
                "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
                "job_ref": "job:analysis-exec", "state": "in_progress", "job_state": "open",
            }))
        assert request.method == "PUT"
        assert request.url.path == "/provider/v1/execution-attempts/" + _EXECUTION_ATTEMPT_REF + "/progress"
        snapshot = json.loads(request.content)
        self.calls.append("attempt.progress:" + snapshot["phase"])
        result = next(self.outcomes, None)
        if isinstance(result, BaseException):
            raise result
        if result is None:
            result = _progress_response(phase=snapshot["phase"], condition_code=snapshot["condition_code"])
        return result if isinstance(result, HttpResponse) else _http(200, result)

    async def retire(self, *, owner):
        assert owner is self.owner
        self.retirements += 1


class _ProgressAPI(ProviderAPI):
    def __init__(self, calls, progress_outcomes=()):
        self.script = _ProgressTransport(calls, progress_outcomes)
        super().__init__(
            SigningIdentity("https://api.example.test", "credential:progress-test",
                            Ed25519PrivateKey.from_private_bytes(bytes(32))),
            self.script, expected_topology="dev-local",
        )
        self.script.owner = self


class _Processor:
    analysis_kind_ref = _ANALYSIS_KIND_REF

    def __init__(
        self,
        calls: list[str],
        outcomes: tuple[object, ...],
    ) -> None:
        self.calls = calls
        self._outcomes = list(outcomes)
        self.requests: list[_analysis_contract.AnalysisRequest] = []
        self.reporters: list[object] = []

    async def ensure_ready(self) -> bool:
        return True

    async def process(
        self,
        request: _analysis_contract.AnalysisRequest,
        /,
        *,
        progress: object,
    ) -> object:
        self.calls.append("analysis.process")
        self.requests.append(request)
        self.reporters.append(progress)
        if not self._outcomes:
            raise AssertionError("no outcomes")
        outcome = self._outcomes.pop(0)
        if type(outcome) is _analysis_contract.AnalysisUnavailable:
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
        return outcome


class _BlockingProcessor:
    analysis_kind_ref = _ANALYSIS_KIND_REF

    def __init__(self, calls: list[str], outcomes: tuple[object, ...]) -> None:
        self.calls = calls
        self._outcomes = list(outcomes)

    async def ensure_ready(self) -> bool:
        return True

    async def process(
        self,
        request: _analysis_contract.AnalysisRequest,
        /,
        *,
        progress: object,
    ) -> object:
        self.calls.append("analysis.process")
        if not self._outcomes:
            raise asyncio.CancelledError
        outcome = self._outcomes.pop(0)
        if type(outcome) is _analysis_contract.AnalysisUnavailable:
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class TestAnalysisExecution(unittest.IsolatedAsyncioTestCase):
    async def test_reuses_request_and_reporter_until_recovery(self) -> None:
        calls: list[str] = []

        async def availability(_available: bool) -> bool:
            calls.append(f"availability:{_available}")
            return True

        async def wait_retry() -> bool:
            calls.append("retry")
            return True

        async def process(
            request: _analysis_contract.AnalysisRequest,
            /,
            *,
            progress: object,
        ) -> object:
            calls.append("analysis.custom")
            processor.requests.append(request)
            processor.reporters.append(progress)
            if calls.count("analysis.custom") == 1:
                await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
                await progress.report(AttemptProgressPhase.RUNNING)  # type: ignore[attr-defined]
            return processor._outcomes.pop(0)

        processor = _Processor(
            calls,
            (
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisSucceeded(
                    _RESULT_SCHEMA_ID, _CANONICAL_RESULT
                ),
            ),
        )

        # Override the local process only for this test to exercise progress usage.
        processor.process = process  # type: ignore[method-assign]
        client = _ProgressAPI(
            calls,
            (
                _progress_response(phase=AttemptProgressPhase.PREPARING, condition_code=None
                ),
                _progress_response(phase=AttemptProgressPhase.RUNNING, condition_code=None
                ),
            ),
        )

        with self.assertLogs("magnet_provider", level=logging.INFO):
            outcome = await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=client,
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait_retry,
            )

        self.assertIs(type(outcome), _analysis_contract.AnalysisSucceeded)
        self.assertEqual(len(processor.requests), 3)
        self.assertIs(processor.requests[0], processor.requests[1])
        self.assertIs(processor.requests[1], processor.requests[2])
        self.assertIs(processor.reporters[0], processor.reporters[1])
        self.assertIs(processor.reporters[1], processor.reporters[2])

    async def test_separate_executions_have_separate_progress_owners(self) -> None:
        calls: list[str] = []
        processor = _Processor(
            calls,
            (
                _analysis_contract.AnalysisIndeterminate(),
                _analysis_contract.AnalysisIndeterminate(),
            ),
        )
        client = _ProgressAPI(calls)
        event_logging = _capturing_event_logging([])

        async def unexpected_availability(_available: bool) -> bool:
            raise AssertionError("availability callback was not expected")

        async def unexpected_retry() -> bool:
            raise AssertionError("retry callback was not expected")

        for _ in range(2):
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=event_logging,
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=client,
                analysis_processor=processor,
                report_availability=unexpected_availability,
                wait_before_retry=unexpected_retry,
            )

        first, second = processor.reporters
        self.assertIsNot(first, second)
        self.assertNotEqual(first, second)
        self.assertNotIn("_ProgressAPI", repr(first))
        self.assertNotIn("ProviderEventLogging", repr(first))

    async def test_phase_regression_is_progress_reporting_failure(self) -> None:
        calls: list[str] = []
        async def ok(_v: bool) -> bool:
            return True

        async def retry() -> bool:
            return True

        async def process(
            request: _analysis_contract.AnalysisRequest,
            /,
            *,
            progress: object,
        ) -> object:
            calls.append("analysis.process")
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
            await progress.report(AttemptProgressPhase.RUNNING)  # type: ignore[attr-defined]
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
            return _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)

        processor = _Processor(calls, ())
        processor.process = process  # type: ignore[method-assign]

        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI(calls),
                analysis_processor=processor,
                report_availability=ok,
                wait_before_retry=retry,
            )

        self.assertEqual(caught.exception.reason, "progress_reporting_failure")

    async def test_processor_condition_delivery_failure_fails_execution(self) -> None:
        calls: list[str] = []

        class _BadConditionClient(_ProgressAPI):
            async def progress_attempt(self, ref, *, phase, condition_code, owner):
                if condition_code is not None:
                    raise RuntimeError("condition transport")
                return await super().progress_attempt(ref, phase=phase, condition_code=condition_code, owner=owner)

        async def ok(_v: bool) -> bool:
            return True

        async def retry() -> bool:
            return True

        async def process(
            request: _analysis_contract.AnalysisRequest,
            /,
            *,
            progress: object,
        ) -> object:
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
            await progress.report(AttemptProgressPhase.RUNNING)  # type: ignore[attr-defined]
            await progress.report_condition("interpreter_unavailable")  # type: ignore[attr-defined]
            return _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)

        processor = _Processor(calls, ())
        processor.process = process  # type: ignore[method-assign]

        client = _BadConditionClient(calls)
        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=client,
                analysis_processor=processor,
                report_availability=ok,
                wait_before_retry=retry,
            )

        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
        )

    async def test_retry_condition_adapter_exception_is_a_provider_fault(self) -> None:
        calls: list[str] = []

        class _BadRetryConditionClient(_ProgressAPI):
            async def progress_attempt(self, ref, *, phase, condition_code, owner):
                if condition_code is not None:
                    raise RuntimeError("retry condition transport")
                return await super().progress_attempt(ref, phase=phase, condition_code=condition_code, owner=owner)

        async def availability(_available: bool) -> bool:
            return True

        async def retry() -> bool:
            return True

        processor = _Processor(
            calls,
            (
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT),
            ),
        )
        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_BadRetryConditionClient(calls),
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=retry,
            )
        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
        )

    async def test_progress_duplicate_suppression(self) -> None:
        calls: list[str] = []

        async def ok(_v: bool) -> bool:
            return True

        async def retry() -> bool:
            return True

        async def process(
            request: _analysis_contract.AnalysisRequest,
            /,
            *,
            progress: object,
        ) -> object:
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
            await progress.report(AttemptProgressPhase.PREPARING)  # duplicate
            await progress.report(AttemptProgressPhase.RUNNING)  # type: ignore[attr-defined]
            return _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)

        processor = _Processor(calls, ())
        processor.process = process  # type: ignore[method-assign]
        client = _ProgressAPI(
            calls,
            (
                _progress_response(phase=AttemptProgressPhase.PREPARING, condition_code=None
                ),
                _progress_response(phase=AttemptProgressPhase.RUNNING, condition_code=None
                ),
            ),
        )

        await _analysis_execution.execute_analysis_until_available(
            _analysis_request(),
            event_logging=ProviderEventLogging.load(),
            implementation_ref=_IMPLEMENTATION_REF,
            analysis_kind_ref=_ANALYSIS_KIND_REF,
            execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
            report_observation_availability=AsyncMock(return_value=True),
            wait_before_observation=AsyncMock(return_value=True),
            maximum_observation_gap_seconds=1,
            progress_api=client,
            analysis_processor=processor,
            report_availability=ok,
            wait_before_retry=retry,
        )
        # Two duplicates for PREPARING should suppress one call due memoized state.
        self.assertEqual(calls.count("attempt.progress:preparing"), 1)
        self.assertEqual(calls.count("attempt.progress:running"), 1)

    async def test_invalid_progress_response_is_a_provider_fault(self) -> None:
        async def availability(_v: bool) -> bool:
            return True

        async def wait() -> bool:
            return True

        async def process(
            request: _analysis_contract.AnalysisRequest,
            /,
            *,
            progress: object,
        ) -> object:
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
            return _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)

        processor = _Processor([], ())
        processor.process = process  # type: ignore[method-assign]
        client = _ProgressAPI(
            [],
            (
                _progress_response(phase=AttemptProgressPhase.PREPARING, condition_code=None,
                    overrides={"phase": "invalid"},
                ),
            ),
        )

        messages: list[str] = []
        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=_capturing_event_logging(messages),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=client,
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait,
            )

        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
        )
        self.assertTrue(any("provider_event='progress_unconfirmed'" in message for message in messages))

    async def test_drifting_progress_response_is_a_provider_fault(self) -> None:
        async def availability(_available: bool) -> bool:
            return True

        async def wait() -> bool:
            return True

        async def process(
            request: _analysis_contract.AnalysisRequest,
            /,
            *,
            progress: object,
        ) -> object:
            await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
            return _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)

        processor = _Processor([], ())
        processor.process = process  # type: ignore[method-assign]
        client = _ProgressAPI(
            [],
            (
                _progress_response(phase=AttemptProgressPhase.PREPARING, condition_code=None,
                    overrides={"execution_attempt_ref": "execution_attempt:sha256:" + "2" * 64},
                ),
            ),
        )
        messages: list[str] = []
        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=_capturing_event_logging(messages),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=client,
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait,
            )
        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
        )
        self.assertTrue(any("provider_event='progress_unconfirmed'" in message for message in messages))

    async def test_failed_phase_waits_for_fresh_active_read_before_effect(self):
        await self._exercise_phase_gate("open")

    async def test_failed_phase_closed_read_returns_without_effect(self):
        await self._exercise_phase_gate("cancelled")

    async def _exercise_phase_gate(self, job_state):
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()
        api = _ProgressAPI(calls, (_http(503),))

        async def read():
            self.assertEqual(api.script.retirements, 1)
            entered.set()
            await release.wait()
            return _http(200, canonical_json_bytes({
                "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
                "job_ref": "job:analysis-exec", "state": "in_progress",
                "job_state": job_state,
            }))

        async def process(request, *, progress):
            await progress.report(AttemptProgressPhase.PREPARING)
            calls.append("science.effect")
            return _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)

        api.script.read_handler = read
        processor = _Processor(calls, ())
        processor.process = process
        task = asyncio.create_task(_analysis_execution.execute_analysis_until_available(
            _analysis_request(), event_logging=ProviderEventLogging.load(),
            implementation_ref=_IMPLEMENTATION_REF, analysis_kind_ref=_ANALYSIS_KIND_REF,
            execution_attempt_ref=_EXECUTION_ATTEMPT_REF, progress_api=api,
            report_observation_availability=AsyncMock(return_value=True),
            wait_before_observation=AsyncMock(return_value=True), maximum_observation_gap_seconds=2,
            analysis_processor=processor, report_availability=AsyncMock(return_value=True),
            wait_before_retry=AsyncMock(return_value=True),
        ))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            self.assertFalse(task.done())
            self.assertNotIn("science.effect", calls)
            release.set()
            outcome = await asyncio.wait_for(task, 1)
            if job_state == "open":
                self.assertIs(type(outcome), _analysis_contract.AnalysisSucceeded)
                self.assertEqual(calls, ["attempt.progress:preparing", "attempt.read", "science.effect"])
            else:
                self.assertIs(type(outcome), JobCancellationObserved)
                self.assertEqual(calls, ["attempt.progress:preparing", "attempt.read"])
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_recoverable_condition_failure_remains_advisory(self):
        calls, messages = [], []
        processor = _Processor(calls, (
            _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
            _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT),
        ))
        api = _ProgressAPI(calls, (
            _progress_response(phase="preparing"), _http(503),
        ))
        outcome = await _analysis_execution.execute_analysis_until_available(
            _analysis_request(), event_logging=_capturing_event_logging(messages),
            implementation_ref=_IMPLEMENTATION_REF, analysis_kind_ref=_ANALYSIS_KIND_REF,
            execution_attempt_ref=_EXECUTION_ATTEMPT_REF, progress_api=api,
            report_observation_availability=AsyncMock(return_value=True),
            wait_before_observation=AsyncMock(return_value=True), maximum_observation_gap_seconds=1,
            analysis_processor=processor, report_availability=AsyncMock(return_value=True),
            wait_before_retry=AsyncMock(return_value=True),
        )
        self.assertIs(type(outcome), _analysis_contract.AnalysisSucceeded)
        self.assertNotIn("attempt.read", calls)
        self.assertEqual(calls.count("attempt.progress:preparing"), 3)
        self.assertEqual(api.script.retirements, 1)
        unconfirmed = [m for m in messages if "provider_event='progress_unconfirmed'" in m]
        self.assertEqual(len(unconfirmed), 1)
        self.assertIn("reason='api_failure'", unconfirmed[0])
        self.assertIn('"status": 503', unconfirmed[0])

    async def test_protocol_and_impossible_progress_results_are_faults(self) -> None:
        for result in (_http(401), b"invalid response"):
            with self.subTest(result_type=type(result).__name__):
                calls: list[str] = []
                messages: list[str] = []
                with self.assertRaises(
                    _analysis_execution.AnalysisExecutionError
                ) as caught:
                    await _analysis_execution.execute_analysis_until_available(
                        _analysis_request(),
                        event_logging=_capturing_event_logging(messages),
                        implementation_ref=_IMPLEMENTATION_REF,
                        analysis_kind_ref=_ANALYSIS_KIND_REF,
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        report_observation_availability=AsyncMock(return_value=True),
                        wait_before_observation=AsyncMock(return_value=True),
                        maximum_observation_gap_seconds=1,
                        progress_api=_ProgressAPI(calls, (result,)),
                        analysis_processor=_Processor(
                            calls,
                            (
                                _analysis_contract.AnalysisUnavailable(
                                    "interpreter_unavailable"
                                ),
                            ),
                        ),
                        report_availability=AsyncMock(return_value=True),
                        wait_before_retry=AsyncMock(return_value=True),
                    )

                self.assertEqual(
                    caught.exception.reason,
                    _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
                )
                self.assertTrue(any("provider_event='progress_unconfirmed'" in message for message in messages))

    async def test_first_unavailability_recovery_path(self) -> None:
        calls: list[str] = []

        async def availability(available: bool) -> bool:
            calls.append(f"availability:{available}")
            return True

        async def wait() -> bool:
            calls.append("retry")
            return True

        processor = _Processor(
            calls,
            (
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT),
            ),
        )
        with self.assertLogs("magnet_provider", level=logging.INFO) as logs:
            outcome = await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI(calls),
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait,
            )

        self.assertIs(type(outcome), _analysis_contract.AnalysisSucceeded)
        joined = "\n".join(logs.output)
        self.assertIn("analysis_retry_started", joined)
        self.assertIn("analysis_retry_recovered", joined)

    async def test_retry_cancelled_on_control_decline(self) -> None:
        async def availability(_v: bool) -> bool:
            return False

        processor = _Processor(
            [],
            (
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisIndeterminate(),
            ),
        )
        outcome = await _analysis_execution.execute_analysis_until_available(
            _analysis_request(),
            event_logging=ProviderEventLogging.load(),
            implementation_ref=_IMPLEMENTATION_REF,
            analysis_kind_ref=_ANALYSIS_KIND_REF,
            execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
            report_observation_availability=AsyncMock(return_value=True),
            wait_before_observation=AsyncMock(return_value=True),
            maximum_observation_gap_seconds=1,
            progress_api=_ProgressAPI([]),
            analysis_processor=processor,
            report_availability=availability,
            wait_before_retry=lambda: True,
        )
        self.assertIs(type(outcome), _analysis_contract.AnalysisIndeterminate)

    async def test_retry_kind_change_emits_event(self) -> None:
        async def availability(_v: bool) -> bool:
            return True

        async def wait() -> bool:
            return True

        processor = _Processor(
            [],
            (
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisUnavailable("analysis_resource_unavailable"),
                _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT),
            ),
        )
        with self.assertLogs("magnet_provider", level=logging.INFO) as logs:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait,
            )

        joined = "\n".join(logs.output)
        self.assertIn("analysis_retry_started", joined)
        self.assertIn("analysis_retry_kind_changed", joined)
        self.assertIn("analysis_retry_recovered", joined)

    async def test_invalid_processor_carrier_is_rejected(self) -> None:
        class _Private:
            pass

        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=_Processor([], (_Private(),)),
                report_availability=lambda _available: True,
                wait_before_retry=lambda: True,
            )
        self.assertEqual(caught.exception.reason, "invalid_outcome_type")

    async def test_processor_exception_is_reported_without_private_detail(self) -> None:
        class _Bad:
            analysis_kind_ref = _ANALYSIS_KIND_REF

            async def ensure_ready(self) -> bool:
                return True

            async def process(self, *args: object, **_kwargs: object) -> object:
                raise RuntimeError("private processor panic")

        async def bad_availability(_available: bool) -> int:
            return 1

        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=_Bad(),
                report_availability=lambda _available: True,
                wait_before_retry=lambda: True,
            )
        self.assertEqual(caught.exception.reason, "processor_exception")
        self.assertIs(
            type(caught.exception.reason),
            _analysis_execution.AnalysisExecutionFailureReason,
        )
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        self.assertNotIn("private processor panic", str(caught.exception))

    def test_execution_error_has_closed_typed_reason(self) -> None:
        for reason in _analysis_execution.AnalysisExecutionFailureReason:
            error = _analysis_execution.AnalysisExecutionError(reason)
            self.assertIs(error.reason, reason)
            self.assertEqual(error.args, (f"analysis execution failed: {reason.value}",))
        with self.assertRaises(TypeError):
            _analysis_execution.AnalysisExecutionError("processor_exception")  # type: ignore[arg-type]

    async def test_event_destination_failure_is_sanitized(self) -> None:
        calls = 0

        def failing_destination(_message: str) -> None:
            nonlocal calls
            calls += 1
            raise RuntimeError("private destination text")

        logging_snapshot = ProviderEventLogging(
            _destinations={
                event_type: (
                    failing_destination
                    if event_type is _events.AnalysisRetryStarted
                    else (lambda _message: None)
                )
                for event_type in _event_logging._DEFAULT_EVENT_LEVELS
            }
        )
        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=logging_snapshot,
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=_Processor(
                    [],
                    (_analysis_contract.AnalysisUnavailable("interpreter_unavailable"),),
                ),
                report_availability=lambda _available: _async_true(),
                wait_before_retry=lambda: _async_true(),
            )
        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.UNEXPECTED_INTERNAL_EXCEPTION,
        )
        self.assertEqual(calls, 1)
        self.assertNotIn("private destination text", repr(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)

    async def test_retry_cancellation_outranks_cancelled_event_failure(self) -> None:
        cancellation_destination_calls = 0
        retry_wait_started = asyncio.Event()
        retry_joined = asyncio.Event()
        processor_calls = 0

        def failing_cancellation_destination(_message: str) -> None:
            nonlocal cancellation_destination_calls
            cancellation_destination_calls += 1
            raise RuntimeError("private cancellation destination")

        logging_snapshot = ProviderEventLogging(
            _destinations={
                event_type: (
                    failing_cancellation_destination
                    if event_type is _events.AnalysisRetryCancelled
                    else (lambda _message: None)
                )
                for event_type in _event_logging._DEFAULT_EVENT_LEVELS
            }
        )

        class _RetryingProcessor(_Processor):
            async def process(
                self,
                request: _analysis_contract.AnalysisRequest,
                /,
                *,
                progress: object,
            ) -> object:
                nonlocal processor_calls
                processor_calls += 1
                await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
                return _analysis_contract.AnalysisUnavailable(
                    "interpreter_unavailable"
                )

        async def wait_before_retry() -> bool:
            retry_wait_started.set()
            try:
                await asyncio.Future()
            finally:
                retry_joined.set()
            return True

        task = asyncio.create_task(
            _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=logging_snapshot,
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=_RetryingProcessor([], ()),
                report_availability=lambda _available: _async_true(),
                wait_before_retry=wait_before_retry,
            )
        )
        await asyncio.wait_for(retry_wait_started.wait(), timeout=1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await task

        self.assertEqual(cancellation_destination_calls, 1)
        self.assertNotIn("private cancellation destination", str(caught.exception))
        self.assertNotIn("private cancellation destination", repr(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        self.assertTrue(retry_joined.is_set())
        self.assertEqual(processor_calls, 1)

    async def test_callback_validation_and_non_boolean_results(self) -> None:
        processor = _Processor(
            [],
            (_analysis_contract.AnalysisUnavailable("interpreter_unavailable"),),
        )

        async def bad_availability(_available: bool) -> int:
            return 1

        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=processor,
                report_availability=bad_availability,
                wait_before_retry=lambda: True,
            )
        self.assertEqual(caught.exception.reason, "availability_callback_result")

        async def bad_wait() -> int:
            return 1

        class _RetryProcessor(_Processor):
            async def process(
                self,
                request: _analysis_contract.AnalysisRequest,
                /,
                *,
                progress: object,
            ) -> object:
                if self._outcomes[0].__class__ is _analysis_contract.AnalysisUnavailable:
                    await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
                return self._outcomes.pop(0)

        async def good_availability(_available: bool) -> bool:
            return True

        processor = _RetryProcessor(
            [],
            (_analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
             _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT)),
        )
        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=processor,
                report_availability=good_availability,
                wait_before_retry=bad_wait,
            )
        self.assertEqual(caught.exception.reason, "retry_callback_result")

    async def test_callback_exceptions_are_retyped(self) -> None:
        processor = _Processor(
            [],
            (
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                _analysis_contract.AnalysisSucceeded(_RESULT_SCHEMA_ID, _CANONICAL_RESULT),
            ),
        )

        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=processor,
                report_availability=lambda _available: (_ for _ in ()).throw(ValueError("boom")),  # type: ignore[misc]
                wait_before_retry=lambda: True,
            )
        self.assertEqual(caught.exception.reason, "availability_callback_exception")

        async def bad_wait() -> bool:
            raise RuntimeError("bad retry")

        class _RetryProcessor(_Processor):
            async def process(
                self,
                request: _analysis_contract.AnalysisRequest,
                /,
                *,
                progress: object,
            ) -> object:
                await progress.report(AttemptProgressPhase.PREPARING)  # type: ignore[attr-defined]
                return self._outcomes.pop(0)

        async def good_availability(_available: bool) -> bool:
            return True

        with self.assertRaises(_analysis_execution.AnalysisExecutionError) as caught:
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI([]),
                analysis_processor=_RetryProcessor(
                    [],
                    (
                        _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                        _analysis_contract.AnalysisSucceeded(
                            _RESULT_SCHEMA_ID,
                            _CANONICAL_RESULT,
                        ),
                    ),
                ),
                report_availability=good_availability,
                wait_before_retry=bad_wait,
            )
        self.assertEqual(caught.exception.reason, "retry_callback_exception")

    async def test_cancellation_after_retry_is_forwarded(self) -> None:
        calls: list[str] = []

        processor = _BlockingProcessor(
            calls,
            (  # first attempt reports unavailable then block
                _analysis_contract.AnalysisUnavailable("interpreter_unavailable"),
                asyncio.CancelledError(),
            ),
        )

        async def availability(_available: bool) -> bool:
            calls.append("availability")
            return True

        async def wait_retry() -> bool:
            await asyncio.sleep(0)
            return True

        async def wait_callback() -> bool:
            retry_wait_started.set()
            await asyncio.Event().wait()
            return True

        retry_wait_started = asyncio.Event()

        task = asyncio.create_task(
            _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI(calls),
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait_callback,
            ),
            name="provider-analysis",
        )

        await asyncio.wait_for(retry_wait_started.wait(), timeout=1)
        task.cancel()
        with self.assertLogs("magnet_provider", level=logging.INFO) as logs:
            with self.assertRaises(asyncio.CancelledError):
                await task
        joined = "\n".join(logs.output)
        self.assertIn("analysis_retry_cancelled", joined)
        self.assertIn("control_stage='task_cancelled'", joined)

    async def test_rejected_inputs_fail_before_effects(self) -> None:
        calls: list[str] = []

        with self.assertRaises(TypeError):
            await _analysis_execution.execute_analysis_until_available(
                "not-request",  # type: ignore[arg-type]
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                report_observation_availability=AsyncMock(return_value=True),
                wait_before_observation=AsyncMock(return_value=True),
                maximum_observation_gap_seconds=1,
                progress_api=_ProgressAPI(calls),
                analysis_processor=_Processor([], (_analysis_contract.AnalysisIndeterminate(),)),
                report_availability=lambda _available: True,
                wait_before_retry=lambda: True,
            )
        self.assertEqual(calls, [])

        # Runtime composition supplies the SDK owner; no duplicate concrete-type admission.


if __name__ == "__main__":
    import unittest

    unittest.main()


async def _async_true() -> bool:
    return True
