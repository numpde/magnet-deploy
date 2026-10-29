"""Prove generic interpretation and its E01 composition without live models."""

from __future__ import annotations

from types import SimpleNamespace

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

import asyncio
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet.stairway.e_01_jvae_nmrexp.client_input import (
    Client1HNmrInput,
    ClientInputError,
)

from magnet_provider.analysis_contract import (
    AnalysisFailed,
    ClassifiedAnalysisFailure,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.e_01_jvae_nmrexp import processor as e01_tools
from interpreter_endpoint_fixture import authored_endpoint, authored_context
from provider_core.conversation import ConversationFailed
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01AnalysisProcessor,
    E01InterpretationCapability,
    RESULT_SCHEMA_ID,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    E01FailureKind,
    parse_e01_analysis_failure_policy,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationFailed,
    E01GenerationIndeterminate,
    E01GenerationResult,
    E01GenerationRejected,
    E01GenerationTooLarge,
    E01GenerationSucceeded,
    E01GenerationUnavailable,
    E01ModelInputRejected,
)
from magnet_provider.interpreter import (
    InterpretationCandidateRejected,
    InterpretationRejected,
    InterpreterEndpoint,
    InterpreterProtocolError,
    MAX_TURNS_PER_ENDPOINT,
    MAX_INTERPRETER_CONFIGURATION_ID_BYTES,
    MAX_INTERPRETER_MODEL_BYTES,
    InterpreterTransportError,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    interpret,
    require_interpreter_endpoint_identity,
)
from provider_core.job_input import VerifiedJobInput
from magnet_provider.provider_events import InterpreterEndpointFailed
from magnet_provider.text_provenance import ProviderDiagnosticText


REPORTED_MESSAGE = "Provide the molecular formula before retrying. Δ"
_INTERPRETATION_TIMEOUT_SECONDS = 1.0


_TEST_PERMISSION = SimpleNamespace(require_execution=lambda: None)

class _ScriptedEndpointCall:
    def __init__(
        self,
        *responses: dict[str, object] | InterpreterTransportError,
    ) -> None:
        self.responses = list(responses)
        self.prompts: list[list[dict[str, object]]] = []

    async def __call__(
        self,
        prompt: list[dict[str, object]],
        _tools,
    ) -> dict[str, object]:
        # Snapshot the nested message objects: later conversational repair must
        # not make an earlier recorded request appear to contain future turns.
        self.prompts.append(json.loads(json.dumps(prompt)))
        response = self.responses.pop(0)
        if isinstance(response, InterpreterTransportError):
            raise response
        return response


class _MutatingEndpointCall(_ScriptedEndpointCall):
    async def __call__(
        self,
        prompt: list[dict[str, object]],
        _tools,
    ) -> dict[str, object]:
        prompt[2]["content"] = "mutated by failed endpoint"
        return await super().__call__(prompt, _tools)


class _HangingEndpointCall:
    def __init__(self) -> None:
        self.cancelled = False

    async def __call__(
        self,
        _prompt: list[dict[str, object]],
        _tools,
    ) -> dict[str, object]:
        try:
            await asyncio.Future()
        finally:
            self.cancelled = True


class _RecordingGenerationBackend:
    def __init__(
        self,
        result: object | E01GenerationIndeterminate = None,
        *,
        readiness_error: Exception | None = None,
        validation: list[E01ModelInputRejected] | None = None,
    ) -> None:
        self.result = _scripted_generation() if result is None else result
        self.readiness_error = readiness_error
        self.readiness_calls = 0
        self.validation = [] if validation is None else validation
        self.validated: list[Client1HNmrInput] = []
        self.calls: list[tuple[Client1HNmrInput, str]] = []

    async def ensure_ready(self) -> None:
        self.readiness_calls += 1
        if self.readiness_error is not None:
            raise self.readiness_error

    async def validate_model_input(
        self,
        *,
        client_input: Client1HNmrInput,
        report_condition,
    ) -> E01ModelInputRejected | None:
        self.validated.append(client_input)
        if self.validation:
            return self.validation.pop(0)
        return None

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        provider_attempt_key: str,
        result_context: dict,
        maximum_result_bytes: int,
        verbosity,
        report_condition,
    ) -> E01GenerationResult:
        self.calls.append((client_input, provider_attempt_key))
        self.result_context = result_context
        self.maximum_result_bytes = maximum_result_bytes
        self.verbosity = verbosity

        if isinstance(self.result, E01GenerationIndeterminate):
            raise self.result
        return self.result  # type: ignore[return-value]

    async def aclose(self) -> None:
        pass


def _scripted_generation() -> E01GenerationSucceeded:
    return E01GenerationSucceeded(b'{"candidates":[{"log_probability":-1.25,"extra_science":42}]}')




class InterpreterEndpointTests(unittest.TestCase):
    def test_unavailability_requires_a_closed_reason(self) -> None:
        unavailable = InterpreterUnavailable(
            InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
            attempted_configuration_ids=("only",),
        )

        self.assertIs(
            unavailable.reason,
            InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
        )
        self.assertEqual(unavailable.attempted_configuration_ids, ("only",))
        self.assertEqual(
            str(unavailable),
            "endpoints_exhausted; attempted interpreter endpoints: only",
        )
        with self.assertRaisesRegex(
            TypeError,
            "reason must be an InterpreterUnavailableReason",
        ):
            InterpreterUnavailable("endpoints_exhausted")

    def test_provenance_identifiers_are_bounded_and_canonicalizable(self) -> None:
        call = _ScriptedEndpointCall()
        endpoint = InterpreterEndpoint(
            "a" * MAX_INTERPRETER_CONFIGURATION_ID_BYTES,
            "é" * (MAX_INTERPRETER_MODEL_BYTES // 2),
            call,
            conversation=authored_context("a" * MAX_INTERPRETER_CONFIGURATION_ID_BYTES,
                                          "é" * (MAX_INTERPRETER_MODEL_BYTES // 2), tool_owner=e01_tools),
        )
        self.assertIs(endpoint.complete, call)

        for configuration_id, model in (
            ("A", "model"),
            ("a" * (MAX_INTERPRETER_CONFIGURATION_ID_BYTES + 1), "model"),
            ("only", " \t"),
            ("only", "é" * (MAX_INTERPRETER_MODEL_BYTES // 2 + 1)),
        ):
            with self.subTest(configuration_id=configuration_id, model=model[:16]):
                with self.assertRaises(TypeError):
                    authored_endpoint(configuration_id, model, call, tool_owner=e01_tools)

    def test_prepared_endpoint_identity_uses_the_live_endpoint_contract(self) -> None:
        require_interpreter_endpoint_identity(
            configuration_id="only",
            model="model",
        )

        for configuration_id, model in (("UPPER", "model"), ("only", " ")):
            with self.subTest(configuration_id=configuration_id, model=model):
                with self.assertRaises(TypeError):
                    require_interpreter_endpoint_identity(
                        configuration_id=configuration_id,
                        model=model,
                    )


class InterpreterWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self._temporary_directory.name)
        self.generic_prompt_path = root / "generic.md"
        self.e01_prompt_path = root / "e01.md"
        self.correction_prompt_path = root / "correction.md"
        self.generic_prompt_path.write_text("generic-v1\n", encoding="utf-8")
        self.e01_prompt_path.write_text("e01-v1\n", encoding="utf-8")
        self.correction_prompt_path.write_text(
            "correction-v1\n",
            encoding="utf-8",
        )
        self._prompt_patches = (
            patch(
                "magnet_provider.interpreter._SYSTEM_PROMPT_PATH",
                self.generic_prompt_path,
            ),
            patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.processor."
                "_INTERPRETER_PROMPT_PATH",
                self.e01_prompt_path,
            ),
            patch(
                "magnet_provider.interpreter._CORRECTION_PROMPT_PATH",
                self.correction_prompt_path,
            ),
        )
        for prompt_patch in self._prompt_patches:
            prompt_patch.start()

    def tearDown(self) -> None:
        for prompt_patch in reversed(self._prompt_patches):
            prompt_patch.stop()
        self._temporary_directory.cleanup()

    async def test_processor_maps_only_bounded_backend_absence_to_unready(
        self,
    ) -> None:
        unavailable = _RecordingGenerationBackend(
            readiness_error=E01GenerationUnavailable()
        )
        processor = _processor(
            _endpoint("only", _ScriptedEndpointCall()),
            unavailable,
        )

        self.assertFalse(await processor.ensure_ready())
        self.assertEqual(unavailable.readiness_calls, 1)

        invalid = _RecordingGenerationBackend(
            readiness_error=RuntimeError("invalid runner readiness"),
        )
        processor = _processor(
            _endpoint("only", _ScriptedEndpointCall()),
            invalid,
        )
        with self.assertRaisesRegex(RuntimeError, "invalid runner readiness"):
            await processor.ensure_ready()

    async def test_e01_rejected_text_stops_before_interpretation(self) -> None:
        call = _ScriptedEndpointCall()
        generation_backend = _RecordingGenerationBackend()

        processor = _processor(_endpoint("only", call), generation_backend)
        outcome = await processor._interpret_request(_request("private\rinput"), _TEST_PERMISSION)

        self.assertEqual(processor.analysis_kind_ref, ANALYSIS_KIND_REF)
        self.assertEqual(outcome.kind, "provider_input_rejected")
        self.assertIn("U+000D", outcome.reported_message)
        self.assertIn("position 8", outcome.reported_message)
        self.assertEqual(call.prompts, [])
        self.assertEqual(generation_backend.calls, [])

    async def test_missing_prompt_maps_to_explicit_unavailability(self) -> None:
        self.e01_prompt_path.unlink()
        call = _ScriptedEndpointCall()
        generation_backend = _RecordingGenerationBackend()

        outcome = await _processor(
            _endpoint("only", call),
            generation_backend,
        )._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_prompt_unavailable"),
        )
        self.assertEqual(call.prompts, [])
        self.assertEqual(generation_backend.calls, [])

    async def test_all_interpreter_endpoints_map_to_explicit_unavailability(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(InterpreterTransportError())
        fallback = _ScriptedEndpointCall(InterpreterTransportError())
        generation_backend = _RecordingGenerationBackend()

        outcome = await _processor(
            _endpoint("remote", primary),
            generation_backend,
            _endpoint("local", fallback),
        )._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_endpoints_exhausted"),
        )
        self.assertEqual(len(primary.prompts), 1)
        self.assertEqual(len(fallback.prompts), 1)
        self.assertEqual(generation_backend.calls, [])

    async def test_interpretation_deadline_maps_to_explicit_unavailability(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(InterpreterTransportError())
        fallback = _HangingEndpointCall()
        generation_backend = _RecordingGenerationBackend()
        processor = E01AnalysisProcessor(
            interpreter_endpoints=(
                _endpoint("remote", primary),
                _endpoint("local", fallback),
            ),
            interpretation_timeout_seconds=0.01,
            generation_backend=generation_backend,
        )

        outcome = await processor._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_deadline_exceeded"),
        )
        self.assertTrue(fallback.cancelled)
        self.assertEqual(generation_backend.calls, [])

    async def test_verbosity_is_separate_from_scientific_admission_and_generation(self):
        from provider_core.result_verbosity import ResultVerbosity
        for level in ResultVerbosity:
            with self.subTest(level=level):
                call = _ScriptedEndpointCall(_assistant_turn("submit_interpretation", {
                    "value": _semantic_input(), "verbosity": level.value,
                }))
                backend = _RecordingGenerationBackend()
                processor = _processor(_endpoint("only", call), backend)
                request = _request()
                interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
                result = await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)
                self.assertIsInstance(result, AnalysisSucceeded)
                self.assertIs(backend.verbosity, level)
                self.assertEqual(backend.calls[0][0].as_json_dict(), _semantic_input())

    async def test_missing_or_invalid_verbosity_repairs_before_admission(self):
        for arguments in ({"value": _semantic_input()},
                          {"value": {**_semantic_input(), "verbosity": "medium"}},
                          {"value": _semantic_input(), "verbosity": "verbose"},
                          {"value": _semantic_input(), "verbosity": []}):
            with self.subTest(arguments=list(arguments)):
                call = _ScriptedEndpointCall(
                    _assistant_turn("submit_interpretation", arguments),
                    _assistant_turn("submit_interpretation", {"value": _semantic_input(), "verbosity": "medium"}, call_id="call-2"),
                )
                backend = _RecordingGenerationBackend()
                processor = _processor(_endpoint("only", call), backend)
                request = _request()
                interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
                result = await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)
                self.assertIsInstance(result, AnalysisSucceeded)
                self.assertEqual(len(call.prompts), 2)
                self.assertEqual(len(backend.calls), 1)
                self.assertEqual(backend.verbosity, "medium")
                self.assertEqual(len(backend.validated), 1)
                feedback = call.prompts[1][4]["content"]
                self.assertIn("verbosity", feedback)
                if "verbosity" not in arguments:
                    self.assertIn("value", feedback)
                    self.assertIn("top-level", feedback)

    async def test_prompts_are_reread_for_each_interpretation(self) -> None:
        call = _ScriptedEndpointCall(
            _submitted_turn(_semantic_input(), call_id="call-1"),
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )
        processor = _processor(_endpoint("only", call), _RecordingGenerationBackend())

        await processor._interpret_request(_request(), _TEST_PERMISSION)
        self.generic_prompt_path.write_text("generic-v2\n", encoding="utf-8")
        self.e01_prompt_path.write_text("e01-v2\n", encoding="utf-8")
        await processor._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            [message["content"] for message in call.prompts[0]],
            ["generic-v1\n", "e01-v1\n", _source_text()],
        )
        self.assertEqual(
            [message["content"] for message in call.prompts[1]],
            ["generic-v2\n", "e01-v2\n", _source_text()],
        )

    async def test_three_turn_limit_preserves_assistant_tool_context(self) -> None:
        first = _unknown_turn("call-1")
        second = _unknown_turn("call-2")
        third = _unknown_turn("call-3")
        call = _ScriptedEndpointCall(first, second, third)
        generation_backend = _RecordingGenerationBackend()

        with self.assertLogs(
            "magnet_provider.provider_event_logging", level="WARNING"
        ) as logs:
            outcome = await _processor(
                _endpoint("only", call),
                generation_backend,
            )._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_endpoints_exhausted"),
        )
        self.assertEqual(generation_backend.calls, [])
        self.assertEqual([len(prompt) for prompt in call.prompts], [3, 6, 9])
        self.assertEqual(_semantic_assistant(call.prompts[1][3]), _semantic_assistant(first))
        self.assertEqual(
            call.prompts[1][4],
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": "unexpected_tool_invocation",
            },
        )
        self.assertEqual(_semantic_assistant(call.prompts[2][6]), _semantic_assistant(second))
        self.assertEqual(logs.records[-1].levelname, "WARNING")
        message = logs.records[-1].getMessage()
        for fact in (
            "interpreter_event='endpoint_failed'",
            "configuration_id='only'",
            "failure_kind='protocol'",
            "failure_reason='unexpected_tool_invocation'",
            "failure_state='repair_exhausted'",
        ):
            self.assertIn(fact, message)

    async def test_model_admission_rejection_repairs_in_the_same_conversation(
        self,
    ) -> None:
        diagnostic = ProviderDiagnosticText(
            "Cannot prepare model input: solvent='chloroform' has no loaded mapping."
        )
        first = _submitted_turn(_semantic_input(), call_id="call-1")
        call = _ScriptedEndpointCall(
            first,
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )
        admission_calls = 0

        async def admit(_value: Client1HNmrInput) -> None:
            nonlocal admission_calls
            admission_calls += 1
            if admission_calls == 1:
                raise InterpretationCandidateRejected(diagnostic)

        result = await interpret(
            source_text=_source_text(),
            capability=E01InterpretationCapability(),
            endpoints=(_endpoint("only", call),),
            interpretation_timeout_seconds=1,
            report_endpoint_failure=_ignore_event,
            admit_interpretation=admit,
        )

        self.assertEqual(result.configuration_id, "only")
        self.assertEqual(admission_calls, 2)
        repair_messages = call.prompts[1][3:]
        self.assertEqual(
            [message["role"] for message in repair_messages],
            ["assistant", "tool", "user"],
        )
        self.assertEqual(_semantic_assistant(repair_messages[0]), _semantic_assistant(first))
        self.assertEqual(repair_messages[1]["content"], diagnostic)
        self.assertEqual(repair_messages[2]["content"], "correction-v1\n")

    async def test_plain_assistant_turn_repairs_without_tool_results(self) -> None:
        plain_turn = {"role": "assistant", "content": "I need to correct that response."}
        call = _ScriptedEndpointCall(
            plain_turn,
            _submitted_turn(_semantic_input()),
        )

        result = await interpret(
            source_text=_source_text(),
            capability=E01InterpretationCapability(),
            endpoints=(_endpoint("only", call),),
            interpretation_timeout_seconds=1,
            report_endpoint_failure=_ignore_event,
        )

        self.assertEqual(result.configuration_id, "only")
        self.assertEqual(
            call.prompts[1][3:],
            [
                plain_turn,
                {"role": "user", "content": "correction-v1\n"},
            ],
        )

    async def test_e01_exhausted_model_admission_classifies_latest_diagnostic(
        self,
    ) -> None:
        diagnostics = [
            ProviderDiagnosticText(
                f"Cannot prepare model input: correction {index} was rejected."
            )
            for index in range(1, MAX_TURNS_PER_ENDPOINT + 1)
        ]
        backend = _RecordingGenerationBackend(
            validation=[E01ModelInputRejected(value) for value in diagnostics]
        )
        call = _ScriptedEndpointCall(
            *(
                _submitted_turn(_semantic_input(), call_id=f"call-{index}")
                for index in range(MAX_TURNS_PER_ENDPOINT)
            )
        )

        outcome = await _processor(_endpoint("only", call), backend)._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            outcome,
            ClassifiedAnalysisFailure("model_input_rejected", diagnostics[-1]),
        )
        self.assertEqual(len(backend.validated), MAX_TURNS_PER_ENDPOINT)
        self.assertEqual(backend.calls, [])

    async def test_only_complete_model_input_repair_exhaustion_is_terminal(
        self,
    ) -> None:
        diagnostics = iter(
            ProviderDiagnosticText(f"Cannot prepare model input: rejection {index}.")
            for index in range(1, 7)
        )

        async def reject(_value: Client1HNmrInput) -> None:
            raise InterpretationCandidateRejected(next(diagnostics))

        primary = _ScriptedEndpointCall(
            *(_submitted_turn(_semantic_input(), call_id=f"p-{i}") for i in range(3))
        )
        fallback = _ScriptedEndpointCall(
            *(_submitted_turn(_semantic_input(), call_id=f"f-{i}") for i in range(3))
        )
        with self.assertRaises(InterpretationRejected) as raised:
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(
                    _endpoint("primary", primary),
                    _endpoint("fallback", fallback),
                ),
                interpretation_timeout_seconds=1,
                report_endpoint_failure=_ignore_event,
                admit_interpretation=reject,
            )

        self.assertEqual(
            raised.exception.diagnostic,
            "Cannot prepare model input: rejection 6.",
        )
        self.assertEqual(
            raised.exception.attempted_configuration_ids,
            ("primary", "fallback"),
        )
        self.assertEqual(raised.exception.configuration_id, "fallback")
        self.assertIsInstance(raised.exception.__cause__, ExceptionGroup)
        assert isinstance(raised.exception.__cause__, ExceptionGroup)
        self.assertEqual(
            [error.correction_failures[-1][1].__cause__.diagnostic
             for error in raised.exception.__cause__.exceptions],
            ["Cannot prepare model input: rejection 3.", "Cannot prepare model input: rejection 6."],
        )

    async def test_malformed_final_carrier_keeps_prior_admission_rejection_unavailable(
        self,
    ) -> None:
        diagnostic = ProviderDiagnosticText(
            "Cannot prepare model input: deterministic rejection."
        )
        admissions = 0

        async def reject(_value: Client1HNmrInput) -> None:
            nonlocal admissions
            admissions += 1
            raise InterpretationCandidateRejected(diagnostic)

        turns = [
            _submitted_turn(_semantic_input(), call_id=f"call-{index}")
            for index in range(1, MAX_TURNS_PER_ENDPOINT + 1)
        ]
        last = turns[-1]
        turns[-1] = {**last, "tool_calls": []}
        events: list[InterpreterEndpointFailed] = []

        with self.assertRaises(InterpreterUnavailable) as raised:
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(_endpoint("only", _ScriptedEndpointCall(*turns)),),
                interpretation_timeout_seconds=1,
                report_endpoint_failure=events.append,
                admit_interpretation=reject,
            )

        self.assertIs(
            raised.exception.reason,
            InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
        )
        self.assertEqual(
            raised.exception.attempted_configuration_ids,
            ("only",),
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(admissions, 2)
        self.assertEqual(events[0].failure_kind, "protocol")
        self.assertEqual(events[0].failure_reason, "invalid_tool_carrier")
        self.assertEqual(events[0].failure_state, "repair_unavailable")
        self.assertIsInstance(raised.exception.__cause__, ExceptionGroup)
        assert isinstance(raised.exception.__cause__, ExceptionGroup)
        self.assertEqual(
            [error.correction_failures[-1][1].__cause__.diagnostic
             for error in raised.exception.__cause__.exceptions],
            [diagnostic],
        )

    async def test_final_protocol_turn_without_repair_context_is_unavailable(
        self,
    ) -> None:
        unrepairable = {"role": "assistant", "content": None, "tool_calls": []}
        call = _ScriptedEndpointCall(
            _unknown_turn("call-1"),
            _unknown_turn("call-2"),
            unrepairable,
        )
        events: list[InterpreterEndpointFailed] = []

        with self.assertRaises(InterpreterUnavailable) as raised:
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(_endpoint("only", call),),
                interpretation_timeout_seconds=1,
                report_endpoint_failure=events.append,
            )

        self.assertIs(
            raised.exception.reason,
            InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].failure_kind, "protocol")
        self.assertEqual(events[0].failure_reason, "invalid_tool_carrier")
        self.assertEqual(events[0].failure_state, "repair_unavailable")
        self.assertIsInstance(raised.exception.__cause__, ExceptionGroup)
        assert isinstance(raised.exception.__cause__, ExceptionGroup)
        self.assertEqual(
            [bool(error.endpoint_failures) for error in raised.exception.__cause__.exceptions],
            [True],
        )

    async def test_fallback_can_accept_after_primary_exhausts_model_input_repair(
        self,
    ) -> None:
        diagnostic = ProviderDiagnosticText(
            "Cannot prepare model input: deterministic rejection."
        )
        admission_calls = 0

        async def admit(_value: Client1HNmrInput) -> None:
            nonlocal admission_calls
            admission_calls += 1
            if admission_calls <= MAX_TURNS_PER_ENDPOINT:
                raise InterpretationCandidateRejected(diagnostic)

        primary = _ScriptedEndpointCall(
            *(
                _submitted_turn(_semantic_input(), call_id=f"p-{index}")
                for index in range(MAX_TURNS_PER_ENDPOINT)
            )
        )
        fallback = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))

        result = await interpret(
            source_text=_source_text(),
            capability=E01InterpretationCapability(),
            endpoints=(
                _endpoint("primary", primary),
                _endpoint("fallback", fallback),
            ),
            interpretation_timeout_seconds=1,
            report_endpoint_failure=_ignore_event,
            admit_interpretation=admit,
        )

        self.assertEqual(result.configuration_id, "fallback")
        self.assertEqual(result.attempted_configuration_ids, ("primary", "fallback"))
        self.assertEqual(admission_calls, MAX_TURNS_PER_ENDPOINT + 1)

    async def test_operational_fallback_failure_prevents_input_rejection_claim(
        self,
    ) -> None:
        diagnostic = ProviderDiagnosticText(
            "Cannot prepare model input: deterministic rejection."
        )

        async def reject(_value: Client1HNmrInput) -> None:
            raise InterpretationCandidateRejected(diagnostic)

        primary = _ScriptedEndpointCall(
            *(_submitted_turn(_semantic_input(), call_id=f"p-{i}") for i in range(3))
        )
        fallback = _ScriptedEndpointCall(InterpreterTransportError("connection"))

        with self.assertRaises(InterpreterUnavailable) as raised:
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(
                    _endpoint("primary", primary),
                    _endpoint("fallback", fallback),
                ),
                interpretation_timeout_seconds=1,
                report_endpoint_failure=_ignore_event,
                admit_interpretation=reject,
            )

        self.assertIs(
            raised.exception.reason,
            InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED,
        )
        self.assertIsInstance(raised.exception.__cause__, ExceptionGroup)
        assert isinstance(raised.exception.__cause__, ExceptionGroup)
        self.assertEqual(
            [error.correction_failures[-1][1].__cause__.diagnostic
             if type(error) is ConversationFailed else str(error)
             for error in raised.exception.__cause__.exceptions],
            [diagnostic, "connection"],
        )

    async def test_fallback_starts_fresh_and_reports_selected_configuration(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(
            _unknown_turn("primary-1"),
            _unknown_turn("primary-2"),
            _unknown_turn("primary-3"),
        )
        fallback = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))
        generation_backend = _RecordingGenerationBackend()

        processor = _processor(
            _endpoint("remote", primary, model="remote-model"),
            generation_backend,
            _endpoint("local", fallback, model="local-model"),
        )
        request = _request()
        interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
        outcome = await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)

        self.assertIsInstance(outcome, AnalysisSucceeded)
        self.assertEqual([len(prompt) for prompt in primary.prompts], [3, 6, 9])
        self.assertEqual(len(fallback.prompts[0]), 3)
        self.assertIs(outcome.canonical_result, generation_backend.result.canonical_result)
        self.assertEqual(outcome.result_schema_id, RESULT_SCHEMA_ID)
        self.assertEqual(generation_backend.result_context, {
            "schema_id": RESULT_SCHEMA_ID,
            "provider_attempt_key": "e01-test-attempt",
            "interpretation": {
                "attempted_configuration_ids": ["remote", "local"],
                "configuration_id": "local", "model": "local-model",
            },
        })
        self.assertEqual(
            generation_backend.calls,
            [
                (
                    Client1HNmrInput.from_json_dict(_semantic_input()),
                    "e01-test-attempt",
                )
            ],
        )

    async def test_transport_failure_falls_back_without_protocol_repair(self) -> None:
        primary = _MutatingEndpointCall(InterpreterTransportError(diagnostic="Model endpoint reported: certificate verification failed."))
        fallback = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))

        with self.assertLogs(
            "magnet_provider.provider_event_logging", level="INFO"
        ) as logs:
            processor = _processor(
                _endpoint("remote", primary),
                _RecordingGenerationBackend(),
                _endpoint("local", fallback),
            )
            request = _request()
            interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
            outcome = await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)

        self.assertIsInstance(outcome, AnalysisSucceeded)
        self.assertEqual(len(primary.prompts), 1)
        self.assertEqual(len(fallback.prompts), 1)
        self.assertEqual(fallback.prompts[0][2]["content"], _source_text())
        messages = [record.getMessage() for record in logs.records]
        self.assertEqual(
            [record.levelname for record in logs.records],
            ["WARNING", "INFO"],
        )
        for fact in (
            "interpreter_event='endpoint_failed'",
            "configuration_id='remote'",
            "failure_kind='transport'",
            "failure_reason='unclassified'",
            "certificate verification failed",
            "provider_attempt_key='e01-test-attempt'",
        ):
            self.assertIn(fact, messages[0])
        for fact in (
            "interpreter_event='route'",
            "provider_attempt_key='e01-test-attempt'",
            "disposition='submitted_interpretation'",
            "configuration_id='local'",
            "attempted_configuration_ids=('remote', 'local')",
        ):
            self.assertIn(fact, messages[1])

    async def test_interpretation_deadline_cancels_fallback_and_reports_route(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(InterpreterTransportError())
        fallback = _HangingEndpointCall()

        with self.assertRaises(InterpreterUnavailable) as raised:
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(
                    authored_endpoint("remote", "remote-model", primary, tool_owner=e01_tools),
                    authored_endpoint("local", "local-model", fallback, tool_owner=e01_tools),
                ),
                interpretation_timeout_seconds=0.01,
                report_endpoint_failure=_ignore_event,
            )

        self.assertEqual(
            raised.exception.attempted_configuration_ids,
            ("remote", "local"),
        )
        self.assertIs(
            raised.exception.reason,
            InterpreterUnavailableReason.DEADLINE_EXCEEDED,
        )
        self.assertTrue(fallback.cancelled)
        self.assertEqual(len(primary.prompts), 1)

    async def test_deadline_preserves_independent_admission_failure(self):
        failure = ValueError("private validation evidence")

        async def admit(_value):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as cancellation:
                raise cancellation from failure

        with self.assertRaises(TimeoutError) as caught:
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(_endpoint("only", _ScriptedEndpointCall(
                    _submitted_turn(_semantic_input(), call_id="call-1"),
                )),),
                interpretation_timeout_seconds=0.01,
                report_endpoint_failure=_ignore_event,
                admit_interpretation=admit,
            )

        cancellation = caught.exception.__cause__
        self.assertIsInstance(cancellation, asyncio.CancelledError)
        self.assertIs(cancellation.__cause__, failure)

    async def test_e01_deadline_does_not_convert_independent_validation_failure(self):
        failure = ValueError("private validation evidence")

        class Backend(_RecordingGenerationBackend):
            async def validate_model_input(self, **kwargs):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError as cancellation:
                    raise cancellation from failure

        backend = Backend()
        processor = E01AnalysisProcessor(
            interpreter_endpoints=(_endpoint("only", _ScriptedEndpointCall(
                _submitted_turn(_semantic_input(), call_id="call-1"),
            )),),
            interpretation_timeout_seconds=0.01,
            generation_backend=backend,
        )
        with self.assertRaises(TimeoutError) as caught:
            await processor._interpret_request(_request(), _TEST_PERMISSION)
        self.assertIs(caught.exception.__cause__.__cause__, failure)
        self.assertEqual(backend.calls, [])
        from magnet_provider.diagnostic_text import core_failure_diagnostic
        diagnostic = core_failure_diagnostic(caught.exception)
        self.assertIn('"exception_type": "ValueError"', diagnostic)
        self.assertNotIn("private validation evidence", diagnostic)

    async def test_interpretation_deadline_must_be_positive_and_finite(
        self,
    ) -> None:
        endpoint = _endpoint("only", _ScriptedEndpointCall())
        for value in (True, 0, -1, float("inf"), float("nan")):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ValueError,
                    "interpretation_timeout_seconds must be positive and finite",
                ):
                    await interpret(
                        source_text=_source_text(),
                        capability=E01InterpretationCapability(),
                        endpoints=(endpoint,),
                        interpretation_timeout_seconds=value,
                        report_endpoint_failure=_ignore_event,
                    )

    async def test_endpoint_timeout_must_use_the_transport_error_channel(
        self,
    ) -> None:
        async def broken_adapter(
            _prompt: list[dict[str, object]],
        _tools,
        ) -> dict[str, object]:
            raise TimeoutError("adapter contract violation")

        with self.assertRaisesRegex(TimeoutError, "adapter contract violation"):
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(
                    authored_endpoint("only", "model", broken_adapter, tool_owner=e01_tools),
                ),
                interpretation_timeout_seconds=1,
                report_endpoint_failure=_ignore_event,
            )

    async def test_reported_problem_is_terminal_and_reaches_processor_unchanged(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(_reported_problem_turn(REPORTED_MESSAGE))
        fallback = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))

        with self.assertLogs(
            "magnet_provider.provider_event_logging",
            level="INFO",
        ) as logs:
            outcome = await _processor(
                _endpoint("remote", primary),
                _RecordingGenerationBackend(),
                _endpoint("local", fallback),
            )._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(
            outcome,
            ClassifiedAnalysisFailure("reported_input_problem", REPORTED_MESSAGE),
        )
        self.assertEqual(len(primary.prompts), 1)
        self.assertEqual(fallback.prompts, [])
        self.assertEqual(logs.records[0].levelname, "INFO")
        message = logs.records[0].getMessage()
        for fact in (
            "interpreter_event='route'",
            "provider_attempt_key='e01-test-attempt'",
            "disposition='reported_input_problem'",
            "configuration_id='remote'",
            "attempted_configuration_ids=('remote',)",
        ):
            self.assertIn(fact, message)
        self.assertNotIn(REPORTED_MESSAGE, message)

    async def test_invalid_reported_message_is_repaired_not_truncated(self) -> None:
        first = _reported_problem_turn("x" * 5_000, call_id="invalid-report")
        call = _ScriptedEndpointCall(
            first,
            _reported_problem_turn(REPORTED_MESSAGE),
        )

        outcome = await _processor(
            _endpoint("only", call),
            _RecordingGenerationBackend(),
        )._interpret_request(_request(), _TEST_PERMISSION)

        self.assertEqual(outcome.reported_message, REPORTED_MESSAGE)
        self.assertEqual(len(call.prompts), 2)
        self.assertEqual(_semantic_assistant(call.prompts[1][3]), _semantic_assistant(first))

    def test_capability_rejects_the_model_internal_unknown_solvent(self) -> None:
        unknown_solvent = _semantic_input()
        unknown_solvent["nmr"]["solvent"] = "not_known"

        with self.assertRaises(InterpreterProtocolError) as raised:
            E01InterpretationCapability().construct_interpretation(
                unknown_solvent
            )

        expected = (
            "This interpretation requires a source-reported solvent, but "
            "solvent = 'not_known' (type=str) is the model-internal "
            "missing-solvent category"
        )
        self.assertEqual(raised.exception.reason, expected)

    def test_capability_rejects_smiles_with_the_exact_value(self) -> None:
        smiles = "C" * 5_000
        value = _semantic_input() | {"smiles": smiles}

        with self.assertRaises(InterpreterProtocolError) as raised:
            E01InterpretationCapability().construct_interpretation(value)

        expected = (
            "This interpretation accepts molecular formula and proton-NMR "
            f"input only, but smiles = {smiles!r} (type=str)"
        )
        self.assertEqual(raised.exception.reason, expected)

    def test_constructor_rejects_null_required_measurements(self) -> None:
        for field in ("solvent", "mhz"):
            with self.subTest(field=field):
                incomplete = _semantic_input()
                incomplete["nmr"][field] = None
                with self.assertRaises(ClientInputError) as rejected:
                    Client1HNmrInput.from_json_dict(incomplete)

                with self.assertRaises(InterpreterProtocolError) as raised:
                    E01InterpretationCapability().construct_interpretation(
                        incomplete
                    )

                expected = str(rejected.exception)
                self.assertEqual(raised.exception.reason, expected)
                self.assertIsNone(raised.exception.__cause__)

    async def test_quoted_number_diagnostic_is_sent_back_exactly(self) -> None:
        malformed = _semantic_input()
        malformed["nmr"]["peaks"][0]["shift_lo"] = "5.801"
        with self.assertRaises(InterpreterProtocolError) as rejected:
            E01InterpretationCapability().construct_interpretation(malformed)

        first = _submitted_turn(malformed)
        call = _ScriptedEndpointCall(
            first,
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )

        result = await interpret(
            source_text=_source_text(),
            capability=E01InterpretationCapability(),
            endpoints=(_endpoint("only", call),),
            interpretation_timeout_seconds=1,
            report_endpoint_failure=_ignore_event,
        )

        expected = rejected.exception.reason
        self.assertEqual(result.configuration_id, "only")
        self.assertEqual(call.prompts[1][4]["content"], expected)

    async def test_large_invalid_value_sends_exact_capability_diagnostic(
        self,
    ) -> None:
        malformed = _semantic_input()
        malformed["nmr"]["mhz"] = "x" * 5_000
        with self.assertRaises(InterpreterProtocolError) as rejected:
            E01InterpretationCapability().construct_interpretation(malformed)

        first = _submitted_turn(malformed)
        call = _ScriptedEndpointCall(
            first,
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )

        result = await interpret(
            source_text=_source_text(),
            capability=E01InterpretationCapability(),
            endpoints=(_endpoint("only", call),),
            interpretation_timeout_seconds=1,
            report_endpoint_failure=_ignore_event,
        )

        expected = rejected.exception.reason
        self.assertEqual(call.prompts[1][4]["content"], expected)
        self.assertEqual(result.configuration_id, "only")

    async def test_large_invalid_value_reaches_fallback_event_exactly(self) -> None:
        malformed = _semantic_input()
        malformed["nmr"]["mhz"] = "x" * 5_000
        with self.assertRaises(InterpreterProtocolError) as rejected:
            E01InterpretationCapability().construct_interpretation(malformed)

        submitted = tuple(_submitted_turn(malformed, call_id=f"invalid-{index}")
                          for index in range(MAX_TURNS_PER_ENDPOINT))
        events: list[InterpreterEndpointFailed] = []

        result = await interpret(
            source_text=_source_text(),
            capability=E01InterpretationCapability(),
            endpoints=(
                _endpoint("primary", _ScriptedEndpointCall(*submitted)),
                _endpoint(
                    "fallback",
                    _ScriptedEndpointCall(_submitted_turn(_semantic_input())),
                ),
            ),
            interpretation_timeout_seconds=1,
            report_endpoint_failure=events.append,
        )

        expected = rejected.exception.reason
        self.assertEqual(events[0].failure_reason, expected)
        self.assertEqual(result.configuration_id, "fallback")

    async def test_null_required_measurements_repair_to_input_problem(
        self,
    ) -> None:
        for field, message in (
            ("mhz", "Provide the spectrometer frequency in MHz before retrying."),
            ("solvent", "Provide the NMR solvent before retrying."),
        ):
            with self.subTest(field=field):
                incomplete = _semantic_input()
                incomplete["nmr"][field] = None
                first = _submitted_turn(incomplete)
                call = _ScriptedEndpointCall(
                    first,
                    _reported_problem_turn(message),
                )
                generation_backend = _RecordingGenerationBackend()

                outcome = await _processor(
                    _endpoint("only", call),
                    generation_backend,
                )._interpret_request(_request(), _TEST_PERMISSION)

                self.assertEqual(
                    outcome,
                    ClassifiedAnalysisFailure("reported_input_problem", message),
                )
                self.assertEqual(len(call.prompts), 2)
                self.assertEqual(_semantic_assistant(call.prompts[1][3]), _semantic_assistant(first))
                self.assertEqual(generation_backend.calls, [])

    async def test_assistant_smiles_is_repaired_before_execution(self) -> None:
        smiles = "CCO"
        value = _semantic_input() | {"smiles": smiles}
        first = _submitted_turn(value)
        call = _ScriptedEndpointCall(
            first,
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )
        generation_backend = _RecordingGenerationBackend()

        processor = _processor(
            _endpoint("only", call),
            generation_backend,
        )
        request = _request()
        interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
        outcome = await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)

        self.assertIs(type(outcome), AnalysisSucceeded)
        self.assertEqual(len(call.prompts), 2)
        self.assertEqual(_semantic_assistant(call.prompts[1][3]), _semantic_assistant(first))
        self.assertEqual(
            call.prompts[1][4]["content"],
            "This interpretation accepts molecular formula and proton-NMR "
            f"input only, but smiles = {smiles!r} (type=str)",
        )
        self.assertEqual(
            generation_backend.calls,
            [
                (
                    Client1HNmrInput.from_json_dict(_semantic_input()),
                    "e01-test-attempt",
                )
            ],
        )

    async def test_generation_failure_channel_does_not_capture_admission_errors(self):
        generation_backend = _RecordingGenerationBackend()
        failure = E01GenerationIndeterminate()
        processor = _processor(
            _endpoint("only", _ScriptedEndpointCall(_submitted_turn(_semantic_input()))),
            generation_backend,
        )
        with patch.object(generation_backend, "validate_model_input", side_effect=failure):
            with self.assertRaises(E01GenerationIndeterminate) as caught:
                await processor._interpret_request(_request(), _TEST_PERMISSION)
        self.assertIs(caught.exception, failure)
        self.assertEqual(generation_backend.calls, [])

    async def test_generation_results_map_without_policy_injection(self) -> None:
        request_rejected = ProviderDiagnosticText("runner request evidence")
        execution_failed = ProviderDiagnosticText("runner execution evidence")
        cases = (
            (E01GenerationTooLarge(), ClassifiedAnalysisFailure, "result_too_large", None),
            (
                E01GenerationRejected(request_rejected),
                ClassifiedAnalysisFailure,
                "runner_request_rejected",
                request_rejected,
            ),
            (
                E01GenerationFailed(execution_failed),
                ClassifiedAnalysisFailure,
                "runner_execution_failed",
                execution_failed,
            ),
            (
                E01ModelInputRejected(
                    ProviderDiagnosticText("Cannot prepare model input: drift.")
                ),
                AnalysisUnavailable,
                "runner_admission_changed",
                None,
            ),
        )
        for generation_result, expected_type, expected_code, diagnostic in cases:
            with self.subTest(generation_result=generation_result):
                call = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))
                generation_backend = _RecordingGenerationBackend(
                    generation_result
                )

                processor = _processor(
                    _endpoint("only", call),
                    generation_backend,
                )
                request = _request()
                interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
                outcome = await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)

                self.assertIs(type(outcome), expected_type)
                if expected_code is not None:
                    self.assertEqual(outcome.kind, expected_code)
                if type(outcome) is ClassifiedAnalysisFailure:
                    self.assertEqual(outcome.reported_message, diagnostic)

    async def test_unexpected_generation_result_fails_internally(self) -> None:
        processor = _processor(
            _endpoint(
                "only",
                _ScriptedEndpointCall(_submitted_turn(_semantic_input())),
            ),
            _RecordingGenerationBackend(object()),
        )

        with self.assertRaisesRegex(
            RuntimeError,
            "unexpected generation result",
        ):
            request = _request()
            interpretation = await processor._interpret_request(request, _TEST_PERMISSION)
            await processor._generate_interpretation(request, interpretation, _TEST_PERMISSION)


class PackagedPromptTests(unittest.TestCase):
    def test_all_code_owned_prompts_are_installed_as_markdown(self) -> None:
        for package_name, relative_paths in (
            (
                "magnet_provider",
                ("prompts/interpreter.md", "prompts/protocol_correction.md"),
            ),
            (
                "magnet_provider_bindings.e_01_jvae_nmrexp",
                ("prompts/interpreter.md",),
            ),
        ):
            for relative_path in relative_paths:
                with self.subTest(
                    package_name=package_name,
                    relative_path=relative_path,
                ):
                    prompt = files(package_name).joinpath(
                        *relative_path.split("/")
                    )
                    self.assertTrue(prompt.is_file())
                    self.assertTrue(prompt.read_text(encoding="utf-8").strip())


class AnalysisFailurePolicyTests(unittest.TestCase):
    def test_packaged_policy_resolves_fixed_forwarded_and_local_failures(
        self,
    ) -> None:
        policy_path = files(
            "magnet_provider_bindings.e_01_jvae_nmrexp"
        ).joinpath("analysis_failure_policy.toml")
        policy = parse_e01_analysis_failure_policy(policy_path.read_bytes())

        fixed = policy.resolve(
            ClassifiedAnalysisFailure(
                E01FailureKind.PROVIDER_INPUT_REJECTED.value,
                ProviderDiagnosticText("Cannot prepare input: U+000D at character 8."),
            )
        )
        forwarded = policy.resolve(
            ClassifiedAnalysisFailure(
                E01FailureKind.REPORTED_INPUT_PROBLEM.value,
                REPORTED_MESSAGE,
            )
        )
        model_rejected = policy.resolve(
            ClassifiedAnalysisFailure(
                E01FailureKind.MODEL_INPUT_REJECTED.value,
                REPORTED_MESSAGE,
            )
        )
        request_rejected = policy.resolve(
            ClassifiedAnalysisFailure(
                E01FailureKind.RUNNER_REQUEST_REJECTED.value,
                REPORTED_MESSAGE,
            )
        )
        execution_failed = policy.resolve(
            ClassifiedAnalysisFailure(
                E01FailureKind.RUNNER_EXECUTION_FAILED.value,
                REPORTED_MESSAGE,
            )
        )

        self.assertIs(type(fixed), AnalysisFailed)
        assert fixed is not None
        self.assertEqual(fixed.failure_code, "input_rejected")
        self.assertEqual(
            fixed.failure_message,
            "Cannot prepare input: U+000D at character 8.",
        )
        self.assertIs(type(forwarded), AnalysisFailed)
        assert forwarded is not None
        self.assertEqual(forwarded.failure_code, "input_rejected")
        self.assertEqual(forwarded.failure_message, REPORTED_MESSAGE)
        self.assertIs(type(model_rejected), AnalysisFailed)
        assert model_rejected is not None
        self.assertEqual(model_rejected.failure_code, "input_rejected")
        self.assertEqual(model_rejected.failure_message, REPORTED_MESSAGE)
        self.assertEqual(
            request_rejected,
            AnalysisFailed("runner_request_rejected", REPORTED_MESSAGE),
        )
        self.assertEqual(
            execution_failed,
            AnalysisFailed("runner_execution_failed", REPORTED_MESSAGE),
        )

    def test_oversize_publishes_fixed_terminal_failure_without_private_details(self):
        policy = parse_e01_analysis_failure_policy(files("magnet_provider_bindings.e_01_jvae_nmrexp").joinpath("analysis_failure_policy.toml").read_bytes())
        publication = policy.resolve(ClassifiedAnalysisFailure(E01FailureKind.RESULT_TOO_LARGE.value))
        self.assertIs(type(publication), AnalysisFailed)
        self.assertEqual(publication.failure_code, "result_too_large")
        self.assertIn("too large", publication.failure_message)
        self.assertIn("response limits", publication.failure_message)

    def test_policy_requires_every_e01_failure(self) -> None:
        raw = files("magnet_provider_bindings.e_01_jvae_nmrexp").joinpath(
            "analysis_failure_policy.toml"
        ).read_text(encoding="utf-8")
        incomplete = raw.split("[failures.runner_execution_failed]", 1)[0]

        with self.assertRaisesRegex(ValueError, "cover every failure"):
            parse_e01_analysis_failure_policy(incomplete.encode("utf-8"))


def _endpoint(
    configuration_id: str,
    call: _ScriptedEndpointCall,
    *,
    model: str = "scripted-model",
) -> InterpreterEndpoint:
    return authored_endpoint(configuration_id, model, call, tool_owner=e01_tools)


def _processor(
    first_endpoint: InterpreterEndpoint,
    generation_backend: _RecordingGenerationBackend,
    *remaining_endpoints: InterpreterEndpoint,
) -> E01AnalysisProcessor:
    return E01AnalysisProcessor(
        interpreter_endpoints=(first_endpoint, *remaining_endpoints),
        interpretation_timeout_seconds=_INTERPRETATION_TIMEOUT_SECONDS,
        generation_backend=generation_backend,
    )


def _semantic_assistant(message):
    compared = json.loads(json.dumps(message))
    for call in compared.get("tool_calls", ()):
        try:
            call["function"]["arguments"] = json.loads(call["function"]["arguments"])
        except (ValueError, TypeError):
            pass
    return compared


def _assistant_turn(
    name: str,
    arguments: object,
    *,
    call_id: str = "call-1",
) -> dict[str, object]:
    message: dict[str, object] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments),
                },
            }
        ],
    }
    return message


def _submitted_turn(value: object, *, call_id: str = "call-1") -> dict[str, object]:
    return _assistant_turn(
        "submit_interpretation",
        {"value": value, "verbosity": "max"},
        call_id=call_id,
    )


def _reported_problem_turn(message: str, *, call_id="reported-problem") -> dict[str, object]:
    return _assistant_turn("report_input_problem", {"message": message}, call_id=call_id)


def _unknown_turn(call_id: str) -> dict[str, object]:
    return _assistant_turn("unknown", {}, call_id=call_id)


def _request(specification_text: str | None = None) -> AnalysisRequest:
    if specification_text is None:
        specification_text = _source_text()
    exact_bytes = specification_text.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="e01-test-attempt",
        job_input=VerifiedJobInput(
            identity=FeedInputFacts(
                job_ref="job:interpreter-test",
                input_schema_id=INPUT_SCHEMA,
                input_fingerprint="sha256:" + sha256(exact_bytes).hexdigest(),
                input_byte_length=len(exact_bytes),
            ),
            specification_bytes=specification_text.encode("utf-8"),
        ),
    )


def _source_text() -> str:
    return "unassigned proton NMR description"


def _ignore_event(_message: str) -> None:
    pass


def _semantic_input() -> dict[str, object]:
    return {
        "atom_counts": {"C": 2, "H": 6, "O": 1},
        "nmr": {
            "solvent": "CDCl3",
            "mhz": 400.0,
            "peaks": [
                {
                    "shift_lo": 1.0,
                    "shift_hi": 1.1,
                    "integral": 3.0,
                    "j_vals": [7.0],
                    "multiplicity": "d",
                }
            ],
        },
    }


if __name__ == "__main__":
    unittest.main()
