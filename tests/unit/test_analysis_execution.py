"""Proof of processor execution and retry ownership."""

from __future__ import annotations

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

import asyncio
import ast
import logging
import unittest
from hashlib import sha256
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import magnet_provider.analysis_execution as _analysis_execution
import magnet_provider.analysis_contract as _analysis_contract
from provider_core.job_input import VerifiedJobInput
from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
    AttemptProgressPhase,
    PreparedAttemptProgress,
    prepare_attempt_progress,
)
from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_event_logging as _event_logging
import magnet_provider.provider_events as _events
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptUnavailable,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)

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


def _progress_response(
    command: PreparedAttemptProgress,
    *,
    overrides: dict[str, Any] | None = None,
) -> bytes:
    payload = {
        "condition_code": command.condition_code,
        "execution_attempt_ref": command.execution_attempt_ref,
        "phase": command.phase.value,
        "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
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


class _ProtocolClient:
    def __init__(
        self,
        calls: list[str],
        progress_outcomes: tuple[object, ...] = (),
    ) -> None:
        self.calls = calls
        self.progress_outcomes = list(progress_outcomes)
        self.progress_index = 0

    async def report_attempt_progress(
        self,
        command: PreparedAttemptProgress,
        /,
    ) -> object:
        self.calls.append(f"attempt.progress:{command.phase.value}")
        if self.progress_index >= len(self.progress_outcomes):
            return _progress_response(command)
        outcome = self.progress_outcomes[self.progress_index]
        self.progress_index += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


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
        client = _ProtocolClient(
            calls,
            (
                _progress_response(
                    prepare_attempt_progress(
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.PREPARING,
                        condition_code=None,
                    )
                ),
                _progress_response(
                    prepare_attempt_progress(
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.RUNNING,
                        condition_code=None,
                    )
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
                provider_client=client,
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
        client = _ProtocolClient(calls)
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
                provider_client=client,
                analysis_processor=processor,
                report_availability=unexpected_availability,
                wait_before_retry=unexpected_retry,
            )

        first, second = processor.reporters
        self.assertIsNot(first, second)
        self.assertNotEqual(first, second)
        self.assertNotIn("_ProtocolClient", repr(first))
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
                provider_client=_ProtocolClient(calls),
                analysis_processor=processor,
                report_availability=ok,
                wait_before_retry=retry,
            )

        self.assertEqual(caught.exception.reason, "progress_reporting_failure")

    async def test_processor_condition_delivery_failure_fails_execution(self) -> None:
        calls: list[str] = []

        class _BadConditionClient(_ProtocolClient):
            async def report_attempt_progress(self, command: PreparedAttemptProgress, /) -> object:  # type: ignore[override]
                calls.append(f"attempt.progress:{command.phase.value}")
                if command.condition_code is not None:
                    raise RuntimeError("condition transport")
                return _progress_response(command)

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
                provider_client=client,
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

        class _BadRetryConditionClient(_ProtocolClient):
            async def report_attempt_progress(
                self,
                command: PreparedAttemptProgress,
                /,
            ) -> object:
                calls.append(f"attempt.progress:{command.phase.value}")
                if command.condition_code is not None:
                    raise RuntimeError("retry condition transport")
                return _progress_response(command)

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
                provider_client=_BadRetryConditionClient(calls),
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
        client = _ProtocolClient(
            calls,
            (
                _progress_response(
                    prepare_attempt_progress(
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.PREPARING,
                        condition_code=None,
                    )
                ),
                _progress_response(
                    prepare_attempt_progress(
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.RUNNING,
                        condition_code=None,
                    )
                ),
            ),
        )

        await _analysis_execution.execute_analysis_until_available(
            _analysis_request(),
            event_logging=ProviderEventLogging.load(),
            implementation_ref=_IMPLEMENTATION_REF,
            analysis_kind_ref=_ANALYSIS_KIND_REF,
            execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
            provider_client=client,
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
        client = _ProtocolClient(
            [],
            (
                _progress_response(
                    prepare_attempt_progress(
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.PREPARING,
                        condition_code=None,
                    ),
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
                provider_client=client,
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait,
            )

        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
        )
        self.assertFalse(
            any(
                "provider_event='progress_unconfirmed'" in message
                for message in messages
            )
        )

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
        client = _ProtocolClient(
            [],
            (
                _progress_response(
                    prepare_attempt_progress(
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        phase=AttemptProgressPhase.PREPARING,
                        condition_code=None,
                    ),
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
                provider_client=client,
                analysis_processor=processor,
                report_availability=availability,
                wait_before_retry=wait,
            )
        self.assertEqual(
            caught.exception.reason,
            _analysis_execution.AnalysisExecutionFailureReason.PROGRESS_REPORTING_FAILURE,
        )
        self.assertFalse(
            any("provider_event='progress_unconfirmed'" in message for message in messages)
        )

    async def test_progress_outcomes_without_state_authority_are_advisory(
        self,
    ) -> None:
        for progress_outcome, expected_reason in (
            (
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
                "delivery_unavailable:commit_possible",
            ),
            (ExecutionAttemptNotFound(), "attempt_not_found"),
            (ExecutionAttemptConflict(), "attempt_conflict"),
        ):
            with self.subTest(progress_outcome=type(progress_outcome).__name__):
                calls: list[str] = []
                messages: list[str] = []
                processor = _Processor(
                    calls,
                    (
                        _analysis_contract.AnalysisUnavailable(
                            "interpreter_unavailable"
                        ),
                        _analysis_contract.AnalysisSucceeded(
                            _RESULT_SCHEMA_ID,
                            _CANONICAL_RESULT,
                        ),
                    ),
                )

                outcome = await (
                    _analysis_execution.execute_analysis_until_available(
                        _analysis_request(),
                        event_logging=_capturing_event_logging(messages),
                        implementation_ref=_IMPLEMENTATION_REF,
                        analysis_kind_ref=_ANALYSIS_KIND_REF,
                        execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                        provider_client=_ProtocolClient(
                            calls,
                            (progress_outcome,),
                        ),
                        analysis_processor=processor,
                        report_availability=AsyncMock(return_value=True),
                        wait_before_retry=AsyncMock(return_value=True),
                    )
                )

                self.assertIs(type(outcome), _analysis_contract.AnalysisSucceeded)
                unconfirmed = [
                    message
                    for message in messages
                    if "provider_event='progress_unconfirmed'" in message
                ]
                self.assertEqual(len(unconfirmed), 1)
                self.assertIn(
                    f"reason='{expected_reason}'",
                    unconfirmed[0],
                )

    async def test_protocol_and_impossible_progress_results_are_faults(self) -> None:
        for result in (
            ProviderProtocolFailure(
                ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
            ),
            object(),
        ):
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
                        provider_client=_ProtocolClient(calls, (result,)),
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
                self.assertFalse(
                    any(
                        "provider_event='progress_unconfirmed'" in message
                        for message in messages
                    )
                )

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
                provider_client=_ProtocolClient(calls),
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
            provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient([]),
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
                provider_client=_ProtocolClient(calls),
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
                provider_client=_ProtocolClient(calls),
                analysis_processor=_Processor([], (_analysis_contract.AnalysisIndeterminate(),)),
                report_availability=lambda _available: True,
                wait_before_retry=lambda: True,
            )
        self.assertEqual(calls, [])

        # malformed provider client is rejected before any call.
        with self.assertRaises(TypeError):
            await _analysis_execution.execute_analysis_until_available(
                _analysis_request(),
                event_logging=ProviderEventLogging.load(),
                implementation_ref=_IMPLEMENTATION_REF,
                analysis_kind_ref=_ANALYSIS_KIND_REF,
                execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
                provider_client=object(),
                analysis_processor=_Processor([], (_analysis_contract.AnalysisIndeterminate(),)),
                report_availability=lambda _available: True,
                wait_before_retry=lambda: True,
            )
        self.assertEqual(calls, [])


if __name__ == "__main__":
    import unittest

    unittest.main()


async def _async_true() -> bool:
    return True
