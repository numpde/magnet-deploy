from types import SimpleNamespace
import asyncio
import json
from datetime import UTC, datetime
from hashlib import sha256
import unittest
from unittest.mock import AsyncMock, Mock, patch

from provider_core.analysis import AnalysisFailure, AnalysisSuccess, PreparedAnalysis
from provider_core.attempt_record import AcknowledgedAttempt, LocalExecutionPhase, RecoveryScope, StartPending
from provider_core.adapters.nmr.v1.attempt_request import start_body
from provider_core.validation.upstream.nmr.v1.attempt_response import AttemptAdmission
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, INPUT_SCHEMA, VerifiedJobInput
from provider_core.result_verbosity import ResultVerbosity

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.analysis_contract import (
    AnalysisFailed, AnalysisFailurePolicy, AnalysisFailureRule, AnalysisOutcomeUnresolved, RunAuthority,
)
from magnet_provider.interpreter import InterpretationResult, InterpreterRetirementError, InterpreterUnavailable, InterpreterUnavailableReason
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
from magnet_provider.runner_session import NativeWorkerExited, RunnerRetirementFailed
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationSucceeded, E01GenerationIndeterminate, E01ModelInputRejected,
    E01GenerationFailed, E01GenerationUnavailable,
)
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GenerationSucceeded, GenerationIndeterminate, GenerationInputRejected,
    GenerationExecutionFailed, GenerationUnavailable,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import E01UnixRunnerBackend
from magnet_provider_bindings.e_02_ch_nmrexp.unix_runner_backend import UnixRunnerBackend


def _admission(kind):
    content = b'molecular formula and reported spectra'
    facts = FeedInputFacts('job:session', INPUT_SCHEMA, 'sha256:' + sha256(content).hexdigest(), len(content))
    instructions = VerifiedJobInput(facts, content)
    pending = StartPending(
        RecoveryScope('https://api.example', 'provider:fixture', kind, 'session-test'),
        kind, facts, start_body(facts.job_ref, 'session-test-key'),
    )
    admission = AttemptAdmission(
        execution_attempt_ref='execution_attempt:sha256:' + '1' * 64,
        job_ref=facts.job_ref, analysis_kind_ref=kind, provider_ref='provider:fixture',
        state='in_progress', started_at=datetime(2026, 10, 27, tzinfo=UTC), replayed=False,
    )
    return AcknowledgedAttempt(pending, admission, LocalExecutionPhase.NOT_ENTERED), instructions


def _value(label):
    peak = {'integral': 1.0, 'j_vals': [], 'multiplicity': 's', 'shift_hi': 1.0, 'shift_lo': 1.0}
    spectrum = {'mhz': 400.0, 'peaks': [peak], 'solvent': 'CDCl3'}
    if label == 'e01':
        return Client1HNmrInput.from_json_dict({'atom_counts': {'C': 2, 'H': 6, 'O': 1}, 'nmr': spectrum})
    return ClientNmrInput.from_json_dict({
        'atom_inventory': [
            {'atomic_number': 6, 'isotope': 0, 'formal_charge': 0, 'count': 2},
            {'atomic_number': 8, 'isotope': 0, 'formal_charge': 0, 'count': 1},
        ],
        'nmr': {'1H': spectrum, '13C': {**spectrum, 'mhz': 100.0}},
    })


_TEST_PERMISSION = SimpleNamespace(require_execution=lambda: None)

class _SessionContract:
    def setUp(self):
        self.value = _value(self.label)
        self.interpretation = InterpretationResult(self.value, ResultVerbosity.MEDIUM, 'primary', 'fixture-model', ('primary',))
        self.backend = Mock(
            ensure_ready=AsyncMock(), validate_model_input=AsyncMock(return_value=None),
            generate=AsyncMock(return_value=self.success(b'{"candidates":[]}')), aclose=AsyncMock(),
        )
        self.processor = self.processor_type(
            interpreter_endpoints=SimpleNamespace(retry_seconds=0), interpretation_timeout_seconds=1,
            generation_backend=self.backend,
        )
        kind = self.processor.analysis_kind_ref
        self.authority = RunAuthority(
            RunGenerationIdentity('provider:fixture', kind, 'session-test', CreatedAtWindow(datetime(2026, 10, 1, tzinfo=UTC))),
            self.module.RESULT_SCHEMA_ID, self.module.MAX_RESULT_BYTES,
            AnalysisFailurePolicy((
                AnalysisFailureRule('runner_execution_failed', AnalysisFailed('execution_failed', 'Reviewed failure')),
                AnalysisFailureRule('interpretation_exhausted', AnalysisFailed('interpretation_failed', 'Interpretation could not be completed.')),
            )),
        )
        self.availability, self.retry = AsyncMock(return_value=True), AsyncMock(return_value=True)
        self.session = self.new_session()
        self.acknowledged, self.instructions = _admission(kind)

    def new_session(self):
        return self.processor.create_session(
            authority=self.authority, report_availability=self.availability, wait_before_retry=self.retry,
        )

    async def prepare(self):
        with patch.object(self.module, 'interpret', autospec=True, return_value=self.interpretation):
            return await self.session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())

    async def test_preparation_retains_exact_candidate_without_generation(self):
        prepared = await self.prepare()
        self.assertIs(type(prepared), PreparedAnalysis)
        self.backend.generate.assert_not_awaited()

        async def generate(*, report_condition, **_arguments):
            await report_condition("analysis_started")
            return self.success(b'{"candidates":[]}')

        self.backend.generate.side_effect = generate
        permission = AsyncMock()
        result = await self.session.execute(prepared, report_condition=permission)
        self.assertIs(type(result), AnalysisSuccess)
        self.assertEqual(result.content, b'{"candidates":[]}')
        permission.assert_awaited_once_with("analysis_started")
        arguments = self.backend.generate.await_args.kwargs
        self.assertIs(arguments['report_condition'], permission)
        self.assertIs(arguments['client_input'], self.value)
        self.assertIs(arguments['verbosity'], ResultVerbosity.MEDIUM)
        self.assertEqual(arguments['provider_attempt_key'], 'session-test-key')
        self.assertEqual(arguments['result_context']['interpretation']['model'], 'fixture-model')
        with self.assertRaises(RuntimeError):
            await self.session.execute(prepared, report_condition=AsyncMock())
        await self.session.retire()
        self.backend.aclose.assert_not_awaited()

    async def test_foreign_handle_does_not_consume_admitted_input(self):
        prepared = await self.prepare()
        with self.assertRaises(RuntimeError):
            await self.session.execute(PreparedAnalysis(prepared.identity), report_condition=AsyncMock())
        await self.session.execute(prepared, report_condition=AsyncMock())
        self.backend.generate.assert_awaited_once()
        await self.session.retire()

    async def test_preparation_failures_propagate_without_retry_or_generation(self):
        for reason in InterpreterUnavailableReason:
            with self.subTest(reason=reason):
                owned = self.new_session()
                condition = AsyncMock()
                failure = InterpreterUnavailable(reason, ('primary',))
                cause = RuntimeError('original interpreter failure')
                failure.__cause__ = cause
                try:
                    with patch.object(self.module, 'interpret', autospec=True, side_effect=failure) as interpret:
                        with self.assertRaises(InterpreterUnavailable) as caught:
                            await owned.prepare(self.acknowledged, self.instructions, report_condition=condition)
                    self.assertIs(caught.exception, failure)
                    self.assertIs(caught.exception.__cause__, cause)
                    interpret.assert_awaited_once()
                    condition.assert_not_awaited()
                    self.availability.assert_not_awaited()
                    self.retry.assert_not_awaited()
                finally:
                    await owned.retire()
        self.backend.generate.assert_not_awaited()

    async def test_validation_unavailability_propagates_without_retry(self):
        failure = self.unavailable()
        cause = TimeoutError('original validation timeout')
        failure.__cause__ = cause
        self.backend.validate_model_input.side_effect = failure

        async def interpret_with_admission(**arguments):
            await arguments['admit_interpretation'](self.value)
            return self.interpretation

        condition = AsyncMock()
        try:
            with patch.object(self.module, 'interpret', autospec=True, side_effect=interpret_with_admission) as interpret:
                with self.assertRaises(self.unavailable) as caught:
                    await self.session.prepare(self.acknowledged, self.instructions, report_condition=condition)
            self.assertIs(caught.exception, failure)
            self.assertIs(caught.exception.__cause__, cause)
            interpret.assert_awaited_once()
            self.backend.validate_model_input.assert_awaited_once()
            condition.assert_not_awaited()
            self.availability.assert_not_awaited()
            self.retry.assert_not_awaited()
            self.backend.generate.assert_not_awaited()
        finally:
            await self.session.retire()

    async def test_readiness_unavailability_remains_false_before_admission(self):
        self.backend.ensure_ready.side_effect = self.unavailable()
        self.assertFalse(await self.processor.ensure_ready())
        self.backend.validate_model_input.assert_not_awaited()
        self.backend.generate.assert_not_awaited()

    async def test_generation_unknown_never_repeats_science(self):
        prepared = await self.prepare()
        original = self.indeterminate()
        original.__cause__ = OSError(104, 'private transport detail')
        self.backend.generate.side_effect = original
        with self.assertRaises(AnalysisOutcomeUnresolved) as caught:
            await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertIs(caught.exception.__cause__, original)
        self.assertNotIn('private transport detail', str(caught.exception))
        self.backend.generate.assert_awaited_once()
        self.retry.assert_not_awaited()
        await self.session.retire()

    async def test_observed_exit_bypasses_actual_backend_generation_retry(self):
        backend = self.backend_type(socket_path='/tmp/unused-runner.sock', startup_timeout=1, request_timeout=1, max_retries=0)
        carrier = NativeWorkerExited(object(), EOFError('original native exit'))
        with patch.object(backend._owner, 'use', new=AsyncMock(side_effect=carrier)) as use:
            with self.assertRaises(NativeWorkerExited) as caught:
                await backend.generate(report_condition=_TEST_PERMISSION,
                    client_input=self.value, provider_attempt_key='session-test-key',
                    result_context={}, maximum_result_bytes=self.module.MAX_RESULT_BYTES,
                    verbosity=ResultVerbosity.MEDIUM,
                )
        self.assertIs(caught.exception, carrier)
        use.assert_awaited_once()
        await backend.aclose()

    async def test_validation_checks_phase_permission_before_runner_submission(self):
        backend = self.backend_type(socket_path='/tmp/unused-runner.sock', startup_timeout=1, request_timeout=1, max_retries=0)
        runner = Mock(validate_model_input=AsyncMock())
        permission = Mock()
        failure = RuntimeError('Attempt permission withdrawn')
        permission.require_execution.side_effect = failure
        async def use(operation):
            return await operation(runner)
        with patch.object(backend._owner, 'use', side_effect=use):
            with self.assertRaises(RuntimeError) as caught:
                await backend.validate_model_input(client_input=self.value, report_condition=permission)
        self.assertIs(caught.exception, failure)
        runner.validate_model_input.assert_not_awaited()
        await backend.aclose()

    async def test_validation_exit_bypasses_unavailability_translation(self):
        backend = self.backend_type(socket_path='/tmp/unused-runner.sock', startup_timeout=1, request_timeout=1, max_retries=0)
        carrier = NativeWorkerExited(object(), EOFError('original validation exit'))
        with patch.object(backend._owner, 'use', new=AsyncMock(side_effect=carrier)) as use:
            with self.assertRaises(NativeWorkerExited) as caught:
                await backend.validate_model_input(report_condition=_TEST_PERMISSION, client_input=self.value)
        self.assertIs(caught.exception, carrier)
        use.assert_awaited_once()
        await backend.aclose()

    async def test_post_entry_admission_drift_does_not_restart_preparation(self):
        prepared = await self.prepare()
        self.backend.generate.return_value = self.rejected(ProviderDiagnosticText('private validation evidence'))
        with self.assertRaises(AnalysisOutcomeUnresolved) as caught:
            await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertNotIn('private validation evidence', str(caught.exception))
        self.backend.generate.assert_awaited_once()
        self.retry.assert_not_awaited()
        await self.session.retire()

    async def test_execution_failure_propagates_without_publication_policy(self):
        from magnet_provider.runner_session import RunnerExecutionFailed

        diagnostic = ProviderDiagnosticText('private runner evidence')
        try:
            prepared = await self.prepare()
            self.backend.generate.return_value = self.failed(diagnostic)
            with self.assertRaises(RunnerExecutionFailed) as caught:
                await self.session.execute(prepared, report_condition=AsyncMock())
            self.assertIs(diagnostic, caught.exception.diagnostic)
            self.assertIsNone(caught.exception.__cause__)
            self.backend.generate.assert_awaited_once()
        finally:
            await self.session.retire()

    async def test_native_carrier_binds_original_attempt_before_cleanup_finishes(self):
        prepared = await self.prepare()
        native = object()
        carrier = NativeWorkerExited(native, EOFError('private wire evidence'))
        carrier.cleanup = asyncio.get_running_loop().create_future()
        self.backend.generate.side_effect = carrier
        promoted = RuntimeError('promoted original crash')
        with patch.object(self.module.ObservedWorkerCrash, 'from_session', side_effect=promoted) as promote:
            with self.assertRaises(RuntimeError) as caught:
                await self.session.execute(prepared, report_condition=AsyncMock())
        self.assertIs(caught.exception, promoted)
        self.assertIs(promote.call_args.args[0], self.acknowledged)
        self.assertIs(promote.call_args.kwargs['owner'], self.session)
        self.assertIs(promote.call_args.kwargs['runner'], native)
        self.assertEqual(promote.call_args.kwargs['phase'], 'running')
        self.assertIs(promote.call_args.kwargs['cause'], carrier)
        retirement = asyncio.create_task(self.session.retire())
        await asyncio.sleep(0)
        self.assertFalse(retirement.done())
        carrier.cleanup.set_result(None)
        await retirement
        self.backend.generate.assert_awaited_once()

    async def test_preparing_native_exit_has_preparing_phase(self):
        carrier = NativeWorkerExited(object(), EOFError('private preparation evidence'))
        carrier.cleanup = asyncio.get_running_loop().create_future()
        carrier.cleanup.set_result(None)
        with patch.object(self.module, 'interpret', autospec=True, side_effect=carrier), patch.object(
            self.module.ObservedWorkerCrash, 'from_session', side_effect=RuntimeError('promoted'),
        ) as promote:
            with self.assertRaises(RuntimeError):
                await self.session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())
        self.assertEqual(promote.call_args.kwargs['phase'], 'preparing')
        self.backend.generate.assert_not_awaited()
        await self.session.retire()

    async def test_native_crash_retirement_joins_both_original_cleanup_tasks(self):
        prepared = await self.prepare()
        carrier = NativeWorkerExited(object(), EOFError('original crash'))
        carrier.cleanup = asyncio.get_running_loop().create_future()
        carrier.endpoint_cleanup = asyncio.get_running_loop().create_future()
        self.backend.generate.side_effect = carrier
        with patch.object(self.module.ObservedWorkerCrash, 'from_session', side_effect=RuntimeError('promoted')):
            with self.assertRaises(RuntimeError):
                await self.session.execute(prepared, report_condition=AsyncMock())
        retirement = asyncio.create_task(self.session.retire())
        await asyncio.sleep(0)
        native_error = RuntimeError('native cleanup failed')
        carrier.cleanup.set_exception(native_error)
        await asyncio.sleep(0)
        self.assertFalse(retirement.done())
        endpoint_error = RuntimeError('endpoint cleanup failed')
        carrier.endpoint_cleanup.set_exception(endpoint_error)
        with self.assertRaises(BaseExceptionGroup) as caught:
            await retirement
        self.assertEqual(caught.exception.exceptions, (native_error, endpoint_error))
        self.backend.aclose.assert_not_awaited()

    async def test_unconfirmed_interpreter_cleanup_cannot_retire_successfully(self):
        failure = InterpreterRetirementError('private cleanup evidence')
        with patch.object(self.module, 'interpret', autospec=True, side_effect=failure):
            with self.assertRaises(InterpreterRetirementError) as caught:
                await self.session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())
        self.assertIs(caught.exception, failure)
        with self.assertRaises(InterpreterRetirementError) as retired:
            await self.session.retire()
        self.assertIs(retired.exception, failure)
        self.backend.generate.assert_not_awaited()
        self.backend.aclose.assert_not_awaited()

    async def test_interpreter_and_native_cleanup_failures_are_both_retained(self):
        model_error = OSError('model cleanup')
        native_error = OSError('native cleanup')
        owner = SimpleNamespace(retire=AsyncMock(side_effect=model_error), accepted_result=None)
        run_task = asyncio.create_task(asyncio.sleep(0))
        await run_task
        failure = InterpreterRetirementError('cleanup', owner=owner, run_task=run_task, endpoints=None)
        with patch.object(self.module, 'interpret', autospec=True, side_effect=failure):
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
        self.backend.generate.assert_not_awaited()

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

    async def test_failed_cleanup_remains_failed_without_closing_replacement(self):
        prepared = await self.prepare()
        cleanup = asyncio.get_running_loop().create_future()
        cleanup.set_exception(RuntimeError('original cleanup failed'))
        carrier = RunnerRetirementFailed(EOFError('wire ended'), cleanup)
        self.backend.generate.side_effect = carrier
        with self.assertRaises(RunnerRetirementFailed):
            await self.session.execute(prepared, report_condition=AsyncMock())
        with self.assertRaisesRegex(RuntimeError, 'original cleanup failed'):
            await self.session.retire()
        self.backend.aclose.assert_not_awaited()

    async def test_retirement_joins_cancelled_phase_and_cannot_close_next_session(self):
        entered, exited = asyncio.Event(), asyncio.Event()

        async def generate(**_kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.set()

        self.backend.generate.side_effect = generate
        prepared = await self.prepare()
        execution = asyncio.create_task(self.session.execute(prepared, report_condition=AsyncMock()))
        await entered.wait()
        await self.session.retire()
        self.assertTrue(exited.is_set())
        with self.assertRaises(asyncio.CancelledError):
            await execution
        next_session = self.new_session()
        with patch.object(self.module, 'interpret', autospec=True, return_value=self.interpretation):
            next_prepared = await next_session.prepare(self.acknowledged, self.instructions, report_condition=AsyncMock())
        await self.session.retire()
        self.backend.generate.side_effect = None
        await next_session.execute(next_prepared, report_condition=AsyncMock())
        self.backend.aclose.assert_not_awaited()
        await next_session.retire()


class E01LiveSessionTests(_SessionContract, unittest.IsolatedAsyncioTestCase):
    label = 'e01'
    module = e01
    processor_type = e01.E01AnalysisProcessor
    success = E01GenerationSucceeded
    indeterminate = E01GenerationIndeterminate
    rejected = E01ModelInputRejected
    failed = E01GenerationFailed
    unavailable = E01GenerationUnavailable
    backend_type = E01UnixRunnerBackend


class E02LiveSessionTests(_SessionContract, unittest.IsolatedAsyncioTestCase):
    label = 'e02'
    module = e02
    processor_type = e02.AnalysisProcessor
    success = GenerationSucceeded
    indeterminate = GenerationIndeterminate
    rejected = GenerationInputRejected
    failed = GenerationExecutionFailed
    unavailable = GenerationUnavailable
    backend_type = UnixRunnerBackend
