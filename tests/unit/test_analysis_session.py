"""Magnet consumes prepared science once and retains independent teardown errors."""

from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from nmr_diagnostics import Sensitivity, render
from provider_core.analysis import AnalysisFailure, AnalysisSuccess
from provider_core.analysis_calls import AnalysisCalls
from provider_core.contribution_errors import ScientificRejection
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.hosting import CleanupObservation
from provider_core.interpreter_settings import ManagedInterpreter
from provider_core.payload import EncodedPayload
from provider_core.result_verbosity import ResultVerbosity
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput
from magnet_provider.analysis_session import Session
from magnet_provider.interpretation import Interpreted
from magnet_provider.report import JsonReportCodec
from magnet_provider.scientific_generation import RejectionCode


class AnalysisSessionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = AsyncMock(spec=AnalysisCalls)

        self.calls.host = SimpleNamespace(reader_retirement_seconds=1)
        self.calls.unreported_failure = None
        self.calls.close.return_value = CleanupObservation(1, True, False, ())
        self.interpreter = AsyncMock(spec=ManagedInterpreter)

        self.interpret = AsyncMock(
            return_value=Interpreted(
                ForwardInput("CO", "CDCl3", "CDCl3"),
                ResultVerbosity.MAX,
                {"model": "fixture"},
            )
        )

        self.payload = EncodedPayload(codec=JsonReportCodec("magnet.fixture.v1"), value={"prediction": [1]})
        self.calculate = AsyncMock(return_value=self.payload)
        self.reporting = ReportingSettings(logging_level_name="WARNING")
        self.new_calls = Mock(return_value=self.calls)
        self.new_interpreter = Mock(return_value=self.interpreter)

        self.session = Session(
            new_calls=self.new_calls,
            new_interpreter=self.new_interpreter,
            interpret=self.interpret,
            calculate=self.calculate,
            reporting=self.reporting,
            diagnostic_secrets=("fixture-secret",),
        )

        self.condition = SimpleNamespace(require_execution=Mock())

    async def prepare(self):
        return await self.session.prepare(
            SimpleNamespace(start=SimpleNamespace(body=b'{"provider_attempt_key":"original-attempt"}')),
            SimpleNamespace(specification_bytes=b"source", specification_text="source"),
            report_condition=self.condition,
        )

    async def test_only_the_original_preparation_can_execute_and_only_once(self):
        prepared = await self.prepare()

        with self.assertRaises(RuntimeError):
            await self.session.execute(object(), report_condition=self.condition)

        result = await self.session.execute(prepared, report_condition=self.condition)

        self.assertIsInstance(result, AnalysisSuccess)
        self.assertIs(result.result, self.payload)
        self.assertEqual(self.calculate.call_args.kwargs["attempt_key"], "original-attempt")

        with self.assertRaises(RuntimeError):
            await self.session.execute(prepared, report_condition=self.condition)

        self.calculate.assert_awaited_once()
        await self.session.retire()
        self.calls.close.assert_awaited_once()
        self.interpreter.retire.assert_awaited_once()

    async def test_one_snapshot_reaches_both_scopes_and_failure_without_late_load(self):
        self.interpret.side_effect = ScientificRejection(RejectionCode.INPUT_REJECTED, "fixture-secret")

        with patch.object(ReportingSettings, "load", side_effect=OSError("settings changed after admission")) as load:
            failure = await self.prepare()

        load.assert_not_called()
        self.new_calls.assert_called_once_with(reporting=self.reporting)
        self.new_interpreter.assert_called_once_with(reporting=self.reporting)
        self.assertIs(self.reporting, failure.reporting)
        self.assertNotIn("fixture-secret", render(failure.error, allowed=frozenset(Sensitivity)))
        await self.session.retire()

    async def test_observed_crash_receives_original_snapshot_and_secrets(self):
        from provider_core.process_wire import RemoteScienceError

        await self.prepare()
        cause = RemoteScienceError("native channel lost")
        self.calls.last_failure = cause
        self.calls.host.session = SimpleNamespace(original_exit=object())
        retained_crash = RuntimeError("observed original crash")

        with patch(
            "magnet_provider.analysis_session.ObservedWorkerCrash.from_session",
            return_value=retained_crash
        ) as observed:
            with self.assertRaises(RuntimeError) as raised:
                self.session._raise_native_failure(cause, phase="running")

        self.assertIs(retained_crash, raised.exception)
        self.assertIs(self.reporting, observed.call_args.kwargs["reporting"])
        self.assertEqual(("fixture-secret",), observed.call_args.kwargs["diagnostic_secrets"])
        self.assertIs(self.session.evidence, observed.call_args.kwargs["evidence"])

    async def test_failed_calculation_cannot_be_replayed_and_cleanup_keeps_late_failure(self):
        prepared = await self.prepare()
        science = RuntimeError("scientific operation failed")
        self.calculate.side_effect = science

        with self.assertRaises(RuntimeError) as failed:
            await self.session.execute(prepared, report_condition=self.condition)

        self.assertIs(failed.exception, science)

        with self.assertRaises(RuntimeError):
            await self.session.execute(prepared, report_condition=self.condition)

        self.calculate.assert_awaited_once()
        retirement = OSError("interpreter retirement failed")
        late = OSError("late native failure")
        self.interpreter.retire.side_effect = retirement
        self.calls.unreported_failure = late

        with self.assertRaises(ExceptionGroup) as cleanup:
            await self.session.retire()

        self.assertEqual(cleanup.exception.exceptions, (retirement, late))
        self.calls.close.assert_awaited_once()

    async def test_input_refusal_withholds_private_prose_from_public_failure(self):
        refusal = ScientificRejection(RejectionCode.INPUT_REJECTED, "private-spectrum-sentinel")
        self.interpret.side_effect = refusal
        failure = await self.prepare()

        self.assertIsInstance(failure, AnalysisFailure)
        self.assertEqual(failure.code.value, "input_rejected")
        self.assertNotIn("private-spectrum-sentinel", failure.message)
        self.assertNotIn("private-spectrum-sentinel", render(failure.error, allowed=frozenset({Sensitivity.PUBLIC})))
        await self.session.retire()

    async def test_execute_propagates_scientific_refusal_without_selecting_public_failure(self):
        refusal = ScientificRejection(RejectionCode.INPUT_REJECTED, "private-spectrum-sentinel")
        prepared = await self.prepare()
        self.calculate.side_effect = refusal

        with self.assertRaises(ScientificRejection) as unresolved:
            await self.session.execute(prepared, report_condition=self.condition)

        self.assertIs(unresolved.exception, refusal)
        await self.session.retire()
