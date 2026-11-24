"""Exercise Magnet's scientific dispatch through the installed shared scheduler."""

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from provider_core.interpreter import Interpreter
from provider_core.result_verbosity import ResultVerbosity
from magnet_provider import interpreter
from magnet_provider.interpreter import InterpreterRetirementError, InterpreterUnavailable, InterpreterUnavailableReason, interpret
from magnet_provider.openai_chat_interpreter import INTERPRETATION_LIMITS
from magnet_provider.openai_chat_interpreter import _interpreter_tools
from magnet_provider.runner_session import NativeWorkerExited
from magnet_provider.text_provenance import UserProvidedText


def _reply(name, arguments, call_id="call"):
    return {"role": "assistant", "tool_calls": [{
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }]}


def _model(*replies):
    return SimpleNamespace(
        identity=b'{"configuration_id":"fixture","model":"fixture"}',
        complete=AsyncMock(side_effect=list(replies)), retire=AsyncMock(),
        retirement_confirmed=True,
    )


class _Endpoints:
    def __init__(self, *models):
        self.models = models
        self.identities = tuple((f"model-{index}", "fixture") for index in range(len(models)))
        self.tools = _interpreter_tools(
            submit_interpretation_description="Submit the value.",
            submit_interpretation_value_schema={"type": "object"},
            submit_interpretation_strict=False,
            report_interpretation_problem_description="Report an interpretation problem.",
        )
        self.owner = None
        self.released = False
        self.secrets = ()

    def new_interpretation(self, *, timeout_seconds):
        factories = tuple((lambda model: lambda **grant: model)(model) for model in self.models)
        self.owner = Interpreter(factories, interpretation_budget_seconds=timeout_seconds,
                                 reject_combined_messages_and_tools_over_bytes=1024 * 1024,
                                 **INTERPRETATION_LIMITS,
                                 secrets=self.secrets)
        return self.owner

    def release_interpretation(self, owner, task):
        assert owner is self.owner and task.done() and owner.retirement_confirmed
        self.released = True


class _Capability:
    interpreter_prompt_path = Path(interpreter.__file__).with_name("prompts") / "interpreter.md"

    def construct_interpretation(self, value):
        return value


class SharedInterpreterCompositionTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_initial_context_refuses_before_model_or_science(self):
        model = _model()
        endpoints = _Endpoints(model)
        endpoints.secrets = ('fixture-private-key',)
        admission = AsyncMock()
        with self.assertRaises(InterpreterUnavailable) as caught:
            await interpret(
                source_text=UserProvidedText('fixture-private-key'), capability=_Capability(),
                endpoints=endpoints, interpretation_timeout_seconds=30,
                report_endpoint_failure=lambda event: None,
                retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                admit_interpretation=admission,
            )
        self.assertIs(caught.exception.reason, InterpreterUnavailableReason.INPUT_CONTEXT_REJECTED)
        self.assertEqual(caught.exception.attempted_configuration_ids, ())
        self.assertNotIn('fixture-private-key', str(caught.exception))
        model.complete.assert_not_awaited()
        admission.assert_not_awaited()

    async def test_cleanup_reobservation_keeps_the_exact_accepted_result(self):
        accepted = object()
        owner = SimpleNamespace(accepted_result=accepted, retirement_confirmed=True, retire=AsyncMock())
        endpoints = SimpleNamespace(release_interpretation=unittest.mock.Mock())
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        failure = InterpreterRetirementError("cleanup", owner=owner, run_task=task, endpoints=endpoints)
        await failure.settle()
        self.assertIs(failure.owner.accepted_result, accepted)
        owner.retire.assert_awaited_once()
        endpoints.release_interpretation.assert_called_once_with(owner, task)

    async def test_model_handoff_preserves_private_report_and_admits_once(self):
        first = _model(_reply("report_interpretation_problem", {"message": "Private model report."}))
        second = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}))
        endpoints = _Endpoints(first, second)
        admission = AsyncMock()
        result = await interpret(
            source_text=UserProvidedText("Sample input"), capability=_Capability(),
            endpoints=endpoints, interpretation_timeout_seconds=30,
            report_endpoint_failure=lambda event: None, admit_interpretation=admission,
            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
        )
        self.assertEqual(result.value, {"value": 7})
        self.assertEqual(result.configuration_id, "model-1")
        admission.assert_awaited_once_with({"value": 7})
        self.assertNotIn("Private model report", json.dumps(second.complete.await_args.args))
        self.assertTrue(endpoints.released)

    async def test_cancel_waits_for_admitted_work_and_retains_accepted_value(self):
        model = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}))
        endpoints = _Endpoints(model)
        entered, release = asyncio.Event(), asyncio.Event()

        async def admission(value):
            entered.set()
            await release.wait()

        operation = asyncio.create_task(interpret(
            source_text=UserProvidedText("Sample input"), capability=_Capability(),
            endpoints=endpoints, interpretation_timeout_seconds=30,
            report_endpoint_failure=lambda event: None, admit_interpretation=admission,
            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
        ))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            operation.cancel()
            await asyncio.sleep(0)
            self.assertFalse(operation.done())
            operation.cancel()
            await asyncio.sleep(0)
            self.assertFalse(operation.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await operation
            self.assertEqual(endpoints.owner.accepted_result.value[0], {"value": 7})
            self.assertFalse(endpoints.released)
            model.complete.assert_awaited_once()
        finally:
            release.set()
            await asyncio.gather(operation, return_exceptions=True)

    async def test_cancel_retains_late_native_failure_and_joins_its_cleanup(self):
        model = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}))
        endpoints = _Endpoints(model)
        entered, release, cleanup_entered, cleanup_release = (asyncio.Event() for _ in range(4))
        crash = NativeWorkerExited(object(), EOFError('private native cause'))

        async def cleanup():
            cleanup_entered.set()
            await cleanup_release.wait()

        crash.cleanup = asyncio.create_task(cleanup())

        async def admission(value):
            entered.set()
            await release.wait()
            raise crash

        operation = asyncio.create_task(interpret(
            source_text=UserProvidedText('Sample input'), capability=_Capability(),
            endpoints=endpoints, interpretation_timeout_seconds=30,
            report_endpoint_failure=lambda event: None,
            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
            admit_interpretation=admission,
        ))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            operation.cancel()
            release.set()
            await asyncio.wait_for(cleanup_entered.wait(), 1)
            self.assertFalse(operation.done())
            cleanup_release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await operation
            self.assertIs(caught.exception.__cause__, crash)
            self.assertIs(endpoints.owner.last_failure, crash)
            model.complete.assert_awaited_once()
        finally:
            release.set()
            cleanup_release.set()
            await asyncio.gather(operation, crash.cleanup, return_exceptions=True)

    async def test_cancel_preserves_independent_cause_of_cancelled_model_task(self):
        entered, release = asyncio.Event(), asyncio.Event()
        cleanup_failure = OSError(5, 'private cleanup cause')
        model = _model()

        async def cancelled_model(*args, **kwargs):
            entered.set()
            await release.wait()
            raise asyncio.CancelledError() from cleanup_failure

        model.complete = AsyncMock(side_effect=cancelled_model)
        operation = asyncio.create_task(interpret(
            source_text=UserProvidedText('Sample input'), capability=_Capability(),
            endpoints=_Endpoints(model), interpretation_timeout_seconds=30,
            report_endpoint_failure=lambda event: None,
            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
        ))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            operation.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await operation
            self.assertIsNotNone(caught.exception.__cause__)
            cause = caught.exception.__cause__
            self.assertTrue(cause is cleanup_failure or cause.__cause__ is cleanup_failure)
        finally:
            release.set()
            await asyncio.gather(operation, return_exceptions=True)

    async def test_event_sink_failure_is_retained_without_vetoing_accepted_work(self):
        first = _model(_reply("report_interpretation_problem", {"message": "Private model report."}))
        second = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}))
        endpoints = _Endpoints(first, second)
        sink_failure = OSError('private sink error')
        retained = []

        def failed_sink(event):
            raise sink_failure

        result = await interpret(
            source_text=UserProvidedText("Sample input"), capability=_Capability(),
            endpoints=endpoints, interpretation_timeout_seconds=30,
            report_endpoint_failure=failed_sink, retain_diagnostic_failure=retained.append,
        )
        self.assertEqual(result.value, {'value': 7})
        self.assertEqual(retained, [sink_failure])

    async def test_event_sink_failure_does_not_mask_native_crash(self):
        first = _model(_reply("report_interpretation_problem", {"message": "Private model report."}))
        second = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}))
        endpoints = _Endpoints(first, second)
        crash = NativeWorkerExited(object(), EOFError('private native cause'))
        sink_failure = OSError('private sink error')
        retained = []

        def failed_sink(event):
            raise sink_failure

        with self.assertRaises(NativeWorkerExited) as caught:
            await interpret(
                source_text=UserProvidedText("Sample input"), capability=_Capability(),
                endpoints=endpoints, interpretation_timeout_seconds=30,
                report_endpoint_failure=failed_sink, retain_diagnostic_failure=retained.append,
                admit_interpretation=AsyncMock(side_effect=crash),
            )
        self.assertIs(caught.exception, crash)
        self.assertEqual(retained, [sink_failure])
        await crash.endpoint_cleanup

    async def test_verbosity_does_not_change_scientific_admission(self):
        for level in ResultVerbosity:
            with self.subTest(level=level):
                model = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": level.value}))
                admission = AsyncMock()
                result = await interpret(
                    source_text=UserProvidedText("Sample input"), capability=_Capability(),
                    endpoints=_Endpoints(model), interpretation_timeout_seconds=30,
                    report_endpoint_failure=lambda event: None,
                    retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                    admit_interpretation=admission,
                )
                self.assertIs(result.verbosity, level)
                admission.assert_awaited_once_with({'value': 7})

    async def test_invalid_model_report_is_repaired_before_admission(self):
        model = _model(
            _reply("report_interpretation_problem", {"message": ""}),
            _reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}, "second-call"),
        )
        events, admission = [], AsyncMock()
        result = await interpret(
            source_text=UserProvidedText("Sample input"), capability=_Capability(),
            endpoints=_Endpoints(model), interpretation_timeout_seconds=30,
            report_endpoint_failure=events.append,
            retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
            admit_interpretation=admission,
        )
        self.assertEqual(result.value, {'value': 7})
        self.assertEqual(model.complete.await_count, 2)
        self.assertTrue(any(event.failure_kind == 'correction' for event in events))
        admission.assert_awaited_once_with({'value': 7})

    async def test_capability_prompt_is_read_for_each_interpretation(self):
        with tempfile.TemporaryDirectory() as directory:
            prompt = Path(directory) / 'prompt.md'
            capability = _Capability()
            capability.interpreter_prompt_path = prompt
            for content in ('first prompt', 'second prompt'):
                prompt.write_text(content)
                model = _model(_reply("submit_interpretation", {"value": {"value": 7}, "verbosity": "medium"}))
                await interpret(
                    source_text=UserProvidedText("Sample input"), capability=capability,
                    endpoints=_Endpoints(model), interpretation_timeout_seconds=30,
                    report_endpoint_failure=lambda event: None,
                    retain_diagnostic_failure=lambda failure: self.fail(str(type(failure))),
                )
                messages = model.complete.await_args.args[0]
                self.assertEqual(messages[1]['content'], content)

