"""Qualify product sessions against the installed SDK's preparation contract."""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from provider_core.analysis import AnalysisFailure, AnalysisSuccess, PreparedAnalysis
from provider_core.attempt_record import AcknowledgedAttempt, LocalExecutionPhase, RecoveryScope, StartPending
from provider_core.attempt_request import start_body
from provider_core.attempt_response import AttemptAdmission
from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA, VerifiedJobInput
from provider_core.result_verbosity import ResultVerbosity

from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.analysis_contract import (
    AnalysisFailed, AnalysisFailurePolicy, AnalysisFailureRule, AnalysisOutcomeUnresolved, RunAuthority,
)
from magnet_provider.interpreter import InterpretationResult, InterpreterRetirementError, InterpreterUnavailable, InterpreterUnavailableReason
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
from magnet_provider.runner_session import NativeWorkerExited, RunnerRequestIndeterminate, RunnerRetirementFailed, RunnerTerminalOutcome
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import EmbeddedFixtureBindingConfig
from magnet_provider_bindings.embedded_fixture.processor import EmbeddedFixtureProcessor
from magnet_provider_bindings.g_01_nmr_forward import processor as g01


def _admission(kind, text="ethanol in CDCl3"):
    content = text.encode()
    facts = FeedInputFacts("job:session", INPUT_SCHEMA, "sha256:" + sha256(content).hexdigest(), len(content))
    instructions = VerifiedJobInput(facts, content)
    pending = StartPending(
        RecoveryScope("https://api.example", "provider:fixture", kind, "session-test"),
        kind, facts, start_body(facts.job_ref, "session-test-key"),
    )
    admission = AttemptAdmission(
        execution_attempt_ref="execution_attempt:sha256:" + "1" * 64,
        job_ref=facts.job_ref, analysis_kind_ref=kind, provider_ref="provider:fixture",
        state="in_progress", started_at=datetime(2026, 10, 27, tzinfo=UTC), replayed=False,
    )
    return AcknowledgedAttempt(pending, admission, LocalExecutionPhase.NOT_ENTERED), instructions


def _authority(kind, schema, failure_kind, *, publish=True):
    return RunAuthority(
        RunGenerationIdentity("provider:fixture", kind, "session-test", CreatedAtWindow(datetime(2026, 10, 1, tzinfo=UTC))),
        schema, g01.MAX_RESULT_BYTES,
        AnalysisFailurePolicy((AnalysisFailureRule(failure_kind, AnalysisFailed("input_rejected", "Reviewed failure") if publish else None),)),
    )


class EmbeddedLiveSessionTests(unittest.IsolatedAsyncioTestCase):
    def session(self, *, publish=True):
        processor = EmbeddedFixtureProcessor(EmbeddedFixtureBindingConfig("configured result"))
        return processor.create_session(
            authority=_authority(processor.analysis_kind_ref, "magnet.embedded_fixture.result.v1", "blank_input", publish=publish),
            report_availability=AsyncMock(return_value=True), wait_before_retry=AsyncMock(return_value=True),
        )

    async def test_prepared_handle_is_owned_and_consumed_once(self):
        session = self.session()
        acknowledged, instructions = _admission("embedded_fixture_analysis")
        prepared = await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        self.assertIs(type(prepared), PreparedAnalysis)
        with self.assertRaises(RuntimeError):
            await session.execute(PreparedAnalysis(prepared.identity), report_condition=AsyncMock())
        result = await session.execute(prepared, report_condition=AsyncMock())
        self.assertIs(type(result), AnalysisSuccess)
        self.assertEqual(json.loads(result.content), {
            "job_ref": "job:session", "result_text": "configured result", "schema_id": "magnet.embedded_fixture.result.v1",
        })
        with self.assertRaises(RuntimeError):
            await session.execute(prepared, report_condition=AsyncMock())
        await session.retire()

    async def test_blank_input_uses_authorized_public_failure(self):
        session = self.session()
        acknowledged, instructions = _admission("embedded_fixture_analysis", "   ")
        result = await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        self.assertIs(type(result), AnalysisFailure)
        self.assertEqual((result.code, result.message), ("input_rejected", "Reviewed failure"))
        await session.retire()

    async def test_nonpublishing_failure_remains_unresolved(self):
        session = self.session(publish=False)
        acknowledged, instructions = _admission("embedded_fixture_analysis", "   ")
        with self.assertRaises(AnalysisOutcomeUnresolved):
            await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        await session.retire()

    async def test_retired_session_cannot_prepare_or_execute(self):
        session = self.session()
        acknowledged, instructions = _admission("embedded_fixture_analysis")
        prepared = await session.prepare(acknowledged, instructions, report_condition=AsyncMock())
        await session.retire()
        with self.assertRaises(RuntimeError):
            await session.execute(prepared, report_condition=AsyncMock())
        with self.assertRaises(RuntimeError):
            await session.prepare(acknowledged, instructions, report_condition=AsyncMock())


class G01LiveSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_interpreter_cleanup_cannot_confirm_session_retirement(self):
        failure = InterpreterRetirementError("protected cleanup detail")
        with patch.object(g01, "interpret", autospec=True, side_effect=failure):
            with self.assertRaises(InterpreterRetirementError) as primary:
                await self.session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())
        self.assertIs(primary.exception, failure)
        with self.assertRaises(InterpreterRetirementError) as cleanup:
            await self.session.retire()
        self.assertIs(cleanup.exception, failure)
        self.backend.aclose.assert_not_awaited()

    async def test_interpreter_and_native_cleanup_failures_are_both_retained(self):
        model_error = OSError('model cleanup')
        native_error = OSError('native cleanup')
        owner = SimpleNamespace(retire=AsyncMock(side_effect=model_error), accepted_result=None)
        run_task = asyncio.create_task(asyncio.sleep(0))
        await run_task
        failure = InterpreterRetirementError('cleanup', owner=owner, run_task=run_task, endpoints=None)
        with patch.object(g01, 'interpret', autospec=True, side_effect=failure):
            with self.assertRaises(InterpreterRetirementError):
                await self.session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())
        native = asyncio.get_running_loop().create_future()
        native.set_exception(native_error)
        self.session._cleanup = native
        with self.assertRaises(BaseExceptionGroup) as caught:
            await self.session.retire()
        self.assertIn(model_error, caught.exception.exceptions)
        self.assertIn(native_error, caught.exception.exceptions)

    async def test_session_retains_late_accepted_interpretation_on_retirement(self):
        accepted = object()
        owner = SimpleNamespace(retire=AsyncMock(), accepted_result=accepted, retirement_confirmed=True, last_failure=None)
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        self.session._retain_interpretation(owner, task)
        self.session._processor._interpreter_endpoints = SimpleNamespace(retry_seconds=0, release_interpretation=Mock())
        await self.session.retire()
        self.assertIs(self.session._interpreter_work[0].accepted_result, accepted)
        self.assertIs(self.session._interpreter_work[1], task)

    async def test_first_interpreter_event_sink_failure_is_retained(self):
        first, second = OSError('first'), OSError('second')
        self.session._retain_interpreter_diagnostic_failure(first)
        self.session._retain_interpreter_diagnostic_failure(second)
        self.assertIs(self.session.interpreter_diagnostic_failure, first)

    async def test_cancelled_phase_preserves_independent_cleanup_failure(self):
        failure = OSError(5, 'private cleanup failure')

        async def interrupted():
            raise asyncio.CancelledError() from failure

        with self.assertRaises(asyncio.CancelledError):
            await self.session._run_phase('preparing', interrupted)
        await self.session.retire()
        await self.session.retire()
        self.assertIs(self.session.interpreter_interruption_failure, failure)

    async def test_cancelled_session_reobserves_the_actual_model_owner(self):
        owner = SimpleNamespace(retirement_confirmed=False, accepted_result=None, last_failure=None)

        async def settle():
            owner.retirement_confirmed = True

        owner.retire = AsyncMock(side_effect=settle)
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        self.session._processor._interpreter_endpoints = SimpleNamespace(retry_seconds=0, release_interpretation=Mock())
        self.session._retain_interpretation(owner, task)
        await self.session.retire()
        owner.retire.assert_awaited_once()

    async def test_cancelled_session_waits_for_retained_native_cleanup(self):
        release = asyncio.Event()
        cleanup = asyncio.create_task(release.wait())
        failure = RunnerRetirementFailed(OSError('private'), cleanup)
        owner = SimpleNamespace(retirement_confirmed=True, accepted_result=None, last_failure=failure)
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        self.session._retain_interpretation(owner, task)
        retirement = asyncio.create_task(self.session.retire())
        try:
            await asyncio.sleep(0)
            self.assertFalse(retirement.done())
            release.set()
            await retirement
        finally:
            release.set()
            await asyncio.gather(retirement, cleanup, return_exceptions=True)

    def setUp(self):
        self.value = ForwardInput("  CCO  ", "CDCl3", "CDCl3")
        self.interpretation = InterpretationResult(self.value, ResultVerbosity.MAX, "fixture", "fixture-model", ("fixture",))
        self.backend = Mock(ensure_ready=AsyncMock(return_value=True), predict=AsyncMock(return_value=(RunnerTerminalOutcome.SUCCEEDED, {"result": {"future_field": "preserved"}})), aclose=AsyncMock())
        self.processor = g01.AnalysisProcessor(
            analysis_kind_ref="g01_fixture", interpreter_endpoints=SimpleNamespace(retry_seconds=0),
            interpretation_timeout_seconds=1, runner_backend=self.backend,
        )
        self.availability, self.retry = AsyncMock(return_value=True), AsyncMock(return_value=True)
        self.session = self.processor.create_session(
            authority=_authority("g01_fixture", g01.RESULT_SCHEMA_ID, "provider_input_rejected"),
            report_availability=self.availability, wait_before_retry=self.retry,
        )
        self.acknowledged, self.instructions = _admission("g01_fixture")

    async def prepare(self, interpretation=None):
        with patch.object(g01, "interpret", autospec=True, return_value=self.interpretation if interpretation is None else interpretation):
            return await self.session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())

    async def test_interpretation_prepares_exact_typed_candidate_without_predicting(self):
        prepared = await self.prepare()
        self.assertIs(type(prepared), PreparedAnalysis)
        self.backend.predict.assert_not_awaited()
        result = await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertIs(type(result), AnalysisSuccess)
        self.assertIs(self.backend.predict.await_args.args[0], self.value)
        document = json.loads(result.content)
        self.assertEqual(document["prediction"], {"future_field": "preserved"})
        self.assertEqual(document["model_input"], {"smiles": "  CCO  ", "h_solvent": "CDCl3", "c_solvent": "CDCl3"})
        with self.assertRaises(RuntimeError):
            await self.session.execute(prepared, report_condition=AsyncMock())
        await self.session.retire()
        self.backend.aclose.assert_not_awaited()

    async def test_foreign_handle_cannot_consume_original_candidate(self):
        prepared = await self.prepare()
        with self.assertRaises(RuntimeError):
            await self.session.execute(PreparedAnalysis(prepared.identity), report_condition=AsyncMock())
        await self.session.execute(prepared, report_condition=AsyncMock())
        self.backend.predict.assert_awaited_once()
        await self.session.retire()

    async def test_retry_safe_preparation_reports_condition_then_recovers(self):
        condition = AsyncMock()
        unavailable = InterpreterUnavailable(InterpreterUnavailableReason.PROMPT_UNAVAILABLE, ("fixture",))
        with patch.object(g01, "interpret", autospec=True, side_effect=(unavailable, self.interpretation)) as interpret:
            prepared = await self.session.prepare(self.acknowledged, self.instructions, report_condition=condition)
        self.assertIs(type(prepared), PreparedAnalysis)
        self.assertEqual([call.args[0] for call in condition.await_args_list], ["interpreter_prompt_unavailable", None])
        self.assertEqual([call.args[0] for call in self.availability.await_args_list], [False, True])
        self.retry.assert_awaited_once()
        self.assertEqual(interpret.await_count, 2)
        self.backend.predict.assert_not_awaited()
        await self.session.retire()

    async def test_indeterminate_prediction_remains_unresolved_without_retry(self):
        prepared = await self.prepare()
        self.backend.predict.side_effect = RunnerRequestIndeterminate("private native evidence")
        with self.assertRaises(AnalysisOutcomeUnresolved) as failure:
            await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertNotIn("private native evidence", str(failure.exception))
        self.backend.predict.assert_awaited_once()
        self.retry.assert_not_awaited()
        await self.session.retire()
        self.backend.aclose.assert_not_awaited()

    async def test_retirement_joins_own_prediction_without_closing_shared_backend(self):
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def predict(_value):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.backend.predict.side_effect = predict
        prepared = await self.prepare()
        task = asyncio.create_task(self.session.execute(prepared, report_condition=AsyncMock()))
        await entered.wait()
        await self.session.retire()
        self.assertTrue(stopped.is_set())
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.backend.aclose.assert_not_awaited()

    async def test_original_native_carrier_is_bound_before_its_cleanup_finishes(self):
        prepared = await self.prepare()
        native = object()
        carrier = NativeWorkerExited(native, EOFError("private wire evidence"))
        carrier.cleanup = asyncio.get_running_loop().create_future()
        self.backend.predict.side_effect = carrier
        promoted = RuntimeError("promoted original crash")
        with patch.object(g01.ObservedWorkerCrash, "from_session", side_effect=promoted) as promote:
            with self.assertRaises(RuntimeError) as caught:
                await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertIs(caught.exception, promoted)
        self.assertIs(promote.call_args.args[0], self.acknowledged)
        self.assertIs(promote.call_args.kwargs["owner"], self.session)
        self.assertIs(promote.call_args.kwargs["runner"], native)
        self.assertIs(promote.call_args.kwargs["cause"], carrier)
        self.assertEqual(promote.call_args.kwargs["phase"], "running")
        retirement = asyncio.create_task(self.session.retire())
        await asyncio.sleep(0)
        self.assertFalse(retirement.done())
        carrier.cleanup.set_result(None)
        await retirement
        self.backend.aclose.assert_not_awaited()

    async def test_failed_original_native_cleanup_cannot_confirm_session_retirement(self):
        prepared = await self.prepare()
        cleanup_failure = OSError(5, "private original cleanup evidence")

        async def cleanup():
            raise cleanup_failure

        original_cleanup = asyncio.create_task(cleanup())
        carrier = RunnerRetirementFailed(RuntimeError("original scientific operation"), original_cleanup)
        self.backend.predict.side_effect = carrier
        with self.assertRaises(RunnerRetirementFailed) as operation:
            await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertIs(operation.exception, carrier)
        try:
            with self.assertRaises(OSError) as retirement:
                await self.session.retire()
            self.assertIs(retirement.exception, cleanup_failure)
        finally:
            original_cleanup.exception()
        self.backend.aclose.assert_not_awaited()
