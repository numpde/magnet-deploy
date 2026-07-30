"""Prove generic interpretation and its E01 composition without live models."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from importlib.resources import files
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet_provider.canonical_json import (
    JsonValue,
    parse_canonical_json_bytes,
)
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.controller import (
    AnalysisFailed,
    ClassifiedAnalysisFailure,
    AnalysisIndeterminate,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01AnalysisProcessor,
    E01InterpretationCapability,
    RESULT_SCHEMA_ID,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    E01FailureKind,
    parse_e01_analysis_failure_policy,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_intent import (
    GenerationIntent,
)
from magnet_provider.interpreter import (
    InterpreterEndpoint,
    MAX_INTERPRETER_CONFIGURATION_ID_BYTES,
    MAX_INTERPRETER_MODEL_BYTES,
    InterpreterToolInvocation,
    InterpreterTransportError,
    InterpreterTurn,
    InterpreterUnavailable,
    InterpreterUnavailableReason,
    interpret,
    require_interpreter_endpoint_identity,
)
from magnet_provider.job_input import VerifiedJobInput
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerTerminalOutcome,
)


REPORTED_MESSAGE = "Provide the molecular formula before retrying. Δ"
_SCRIPTED_GENERATION_SEED = 41
_INTERPRETATION_TIMEOUT_SECONDS = 1.0


def _scripted_decode() -> dict[str, JsonValue]:
    return {
        "do_sample": False,
        "max_new_tokens": 8,
        "min_new_tokens": 1,
        "num_beams": 2,
        "num_return_sequences": 2,
        "temperature": "1",
        "top_k": 0,
        "top_p": "1",
        "use_cache": True,
    }


def _scripted_model_input() -> dict[str, JsonValue]:
    return {
        "atom_counts": {"C": 2, "H": 6, "O": 1},
        "nmr": {
            "mhz": "400",
            "peaks": [
                {
                    "integral": "3",
                    "j_vals": ["7"],
                    "multiplicity": "d",
                    "shift_hi": "1.1",
                    "shift_lo": "1",
                }
            ],
            "solvent": "CDCl3",
        },
    }


class _ScriptedEndpointCall:
    def __init__(
        self,
        *responses: InterpreterTurn | InterpreterTransportError,
    ) -> None:
        self.responses = list(responses)
        self.prompts: list[list[dict[str, object]]] = []

    async def __call__(
        self,
        prompt: list[dict[str, object]],
    ) -> InterpreterTurn:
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
    ) -> InterpreterTurn:
        prompt[2]["content"] = "mutated by failed endpoint"
        return await super().__call__(prompt)


class _HangingEndpointCall:
    def __init__(self) -> None:
        self.cancelled = False

    async def __call__(
        self,
        _prompt: list[dict[str, object]],
    ) -> InterpreterTurn:
        try:
            await asyncio.Future()
        finally:
            self.cancelled = True


class _RecordingGenerator:
    def __init__(
        self,
        outcome: RunnerTerminalOutcome | RunnerRequestIndeterminate = (
            RunnerTerminalOutcome.SUCCEEDED
        ),
        *,
        readiness_error: Exception | None = None,
    ) -> None:
        self.outcome = outcome
        self.readiness_error = readiness_error
        self.readiness_calls = 0
        self.calls: list[tuple[Client1HNmrInput, GenerationIntent, str]] = []

    async def ensure_ready(self) -> None:
        self.readiness_calls += 1
        if self.readiness_error is not None:
            raise self.readiness_error

    async def generate(
        self,
        *,
        client_input: Client1HNmrInput,
        generation_intent: GenerationIntent,
        provider_attempt_key: str,
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        self.calls.append(
            (client_input, generation_intent, provider_attempt_key)
        )

        if isinstance(self.outcome, RunnerRequestIndeterminate):
            raise self.outcome
        if self.outcome is RunnerTerminalOutcome.SUCCEEDED:
            response: dict[str, JsonValue] = {
                "branch": "nmr",
                "candidates": [
                    {"text": "C", "token_ids": [7], "tokens": ["C"]}
                    for _ in range(2)
                ],
                "decode": _scripted_decode(),
                "model_input": _scripted_model_input(),
                "seed": _SCRIPTED_GENERATION_SEED,
            }
        else:
            response = {}
        return self.outcome, response


class _RecordingProgress:
    def __init__(self) -> None:
        self.phases: list[AttemptProgressPhase] = []

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        self.phases.append(phase)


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
        self.assertEqual(str(unavailable), "interpreter_unavailable")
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
        )
        self.assertIs(endpoint.call, call)

        for configuration_id, model in (
            ("A", "model"),
            ("a" * (MAX_INTERPRETER_CONFIGURATION_ID_BYTES + 1), "model"),
            ("only", " \t"),
            ("only", "é" * (MAX_INTERPRETER_MODEL_BYTES // 2 + 1)),
        ):
            with self.subTest(configuration_id=configuration_id, model=model[:16]):
                with self.assertRaises(TypeError):
                    InterpreterEndpoint(configuration_id, model, call)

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

    def test_processor_rejects_incomplete_generator_at_composition(self) -> None:
        class MissingReadiness:
            async def generate(self) -> None:
                return None

        class MissingGeneration:
            async def ensure_ready(self) -> None:
                return None

        endpoint = _endpoint("only", _ScriptedEndpointCall())
        for generator, missing_method in (
            (MissingReadiness(), "ensure_ready"),
            (MissingGeneration(), "generate"),
        ):
            with self.subTest(missing_method=missing_method):
                with self.assertRaisesRegex(
                    TypeError,
                    rf"generator\.{missing_method} must be callable",
                ):
                    E01AnalysisProcessor(
                        interpreter_endpoints=(endpoint,),
                        interpretation_timeout_seconds=(
                            _INTERPRETATION_TIMEOUT_SECONDS
                        ),
                        generator=generator,
                    )

    async def test_processor_maps_only_bounded_runner_absence_to_unready(
        self,
    ) -> None:
        unavailable = _RecordingGenerator(readiness_error=TimeoutError())
        processor = _processor(
            _endpoint("only", _ScriptedEndpointCall()),
            unavailable,
        )

        self.assertFalse(await processor.ensure_ready())
        self.assertEqual(unavailable.readiness_calls, 1)

        invalid = _RecordingGenerator(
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
        generator = _RecordingGenerator()

        processor = _processor(_endpoint("only", call), generator)
        progress = _RecordingProgress()
        outcome = await processor.process(
            _request("private\rinput"),
            progress=progress,
        )

        self.assertEqual(processor.analysis_kind_ref, ANALYSIS_KIND_REF)
        self.assertEqual(outcome.kind, "provider_input_rejected")
        self.assertEqual(call.prompts, [])
        self.assertEqual(generator.calls, [])
        self.assertEqual(progress.phases, [AttemptProgressPhase.PREPARING])

    async def test_missing_prompt_maps_to_explicit_unavailability(self) -> None:
        self.e01_prompt_path.unlink()
        call = _ScriptedEndpointCall()
        generator = _RecordingGenerator()
        progress = _RecordingProgress()

        outcome = await _processor(
            _endpoint("only", call),
            generator,
        ).process(_request(), progress=progress)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_prompt_unavailable"),
        )
        self.assertEqual(call.prompts, [])
        self.assertEqual(generator.calls, [])
        self.assertEqual(progress.phases, [AttemptProgressPhase.PREPARING])

    async def test_all_interpreter_endpoints_map_to_explicit_unavailability(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(InterpreterTransportError())
        fallback = _ScriptedEndpointCall(InterpreterTransportError())
        generator = _RecordingGenerator()
        progress = _RecordingProgress()

        outcome = await _processor(
            _endpoint("remote", primary),
            generator,
            _endpoint("local", fallback),
        ).process(_request(), progress=progress)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_endpoints_exhausted"),
        )
        self.assertEqual(len(primary.prompts), 1)
        self.assertEqual(len(fallback.prompts), 1)
        self.assertEqual(generator.calls, [])
        self.assertEqual(
            progress.phases,
            [AttemptProgressPhase.PREPARING],
        )

    async def test_interpretation_deadline_maps_to_explicit_unavailability(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(InterpreterTransportError())
        fallback = _HangingEndpointCall()
        generator = _RecordingGenerator()
        progress = _RecordingProgress()
        processor = E01AnalysisProcessor(
            interpreter_endpoints=(
                _endpoint("remote", primary),
                _endpoint("local", fallback),
            ),
            interpretation_timeout_seconds=0.01,
            generator=generator,
        )

        outcome = await processor.process(_request(), progress=progress)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_deadline_exceeded"),
        )
        self.assertTrue(fallback.cancelled)
        self.assertEqual(generator.calls, [])
        self.assertEqual(progress.phases, [AttemptProgressPhase.PREPARING])

    async def test_prompts_are_reread_for_each_interpretation(self) -> None:
        call = _ScriptedEndpointCall(
            _submitted_turn(_semantic_input(), call_id="call-1"),
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )
        processor = _processor(_endpoint("only", call), _RecordingGenerator())

        await processor.process(_request(), progress=_RecordingProgress())
        self.generic_prompt_path.write_text("generic-v2\n", encoding="utf-8")
        self.e01_prompt_path.write_text("e01-v2\n", encoding="utf-8")
        await processor.process(_request(), progress=_RecordingProgress())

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
        generator = _RecordingGenerator()
        progress = _RecordingProgress()

        with self.assertLogs(
            "magnet_provider.provider_event_logging", level="WARNING"
        ) as logs:
            outcome = await _processor(
                _endpoint("only", call),
                generator,
            ).process(_request(), progress=progress)

        self.assertEqual(
            outcome,
            AnalysisUnavailable("interpreter_endpoints_exhausted"),
        )
        self.assertEqual(generator.calls, [])
        self.assertEqual(progress.phases, [AttemptProgressPhase.PREPARING])
        self.assertEqual([len(prompt) for prompt in call.prompts], [3, 6, 9])
        self.assertEqual(call.prompts[1][3], first.assistant_message)
        self.assertEqual(
            call.prompts[1][4],
            {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": "correction-v1\n",
            },
        )
        self.assertEqual(call.prompts[2][6], second.assistant_message)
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

    async def test_fallback_starts_fresh_and_reports_selected_configuration(
        self,
    ) -> None:
        primary = _ScriptedEndpointCall(
            _unknown_turn("primary-1"),
            _unknown_turn("primary-2"),
            _unknown_turn("primary-3"),
        )
        fallback = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))
        generator = _RecordingGenerator()

        outcome = await _processor(
            _endpoint("remote", primary, model="remote-model"),
            generator,
            _endpoint("local", fallback, model="local-model"),
        ).process(_request(), progress=_RecordingProgress())

        self.assertIsInstance(outcome, AnalysisSucceeded)
        self.assertEqual([len(prompt) for prompt in primary.prompts], [3, 6, 9])
        self.assertEqual(len(fallback.prompts[0]), 3)
        result = parse_canonical_json_bytes(outcome.canonical_result)
        self.assertEqual(
            result["interpretation"],
            {
                "attempted_configuration_ids": ["remote", "local"],
                "configuration_id": "local",
                "model": "local-model",
            },
        )
        self.assertEqual(outcome.result_schema_id, RESULT_SCHEMA_ID)
        self.assertEqual(
            set(result),
            {
                "branch",
                "candidates",
                "decode",
                "interpretation",
                "model_input",
                "provider_attempt_key",
                "schema_id",
                "seed",
            },
        )
        self.assertEqual(result["schema_id"], RESULT_SCHEMA_ID)
        self.assertEqual(result["provider_attempt_key"], "e01-test-attempt")
        self.assertEqual(result["seed"], _SCRIPTED_GENERATION_SEED)
        self.assertEqual(result["decode"], _scripted_decode())
        self.assertEqual(result["model_input"], _scripted_model_input())
        self.assertEqual(result["candidates"][0]["index"], 0)
        self.assertEqual(
            generator.calls,
            [
                (
                    Client1HNmrInput.from_json_dict(_semantic_input()),
                    GenerationIntent(),
                    "e01-test-attempt",
                )
            ],
        )

    async def test_transport_failure_falls_back_without_protocol_repair(self) -> None:
        primary = _MutatingEndpointCall(InterpreterTransportError())
        fallback = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))

        with self.assertLogs(
            "magnet_provider.provider_event_logging", level="INFO"
        ) as logs:
            outcome = await _processor(
                _endpoint("remote", primary),
                _RecordingGenerator(),
                _endpoint("local", fallback),
            ).process(_request(), progress=_RecordingProgress())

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
                    InterpreterEndpoint("remote", "remote-model", primary),
                    InterpreterEndpoint("local", "local-model", fallback),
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
        ) -> InterpreterTurn:
            raise TimeoutError("adapter contract violation")

        with self.assertRaisesRegex(TimeoutError, "adapter contract violation"):
            await interpret(
                source_text=_source_text(),
                capability=E01InterpretationCapability(),
                endpoints=(
                    InterpreterEndpoint("only", "model", broken_adapter),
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
                _RecordingGenerator(),
                _endpoint("local", fallback),
            ).process(_request(), progress=_RecordingProgress())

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
        first = _reported_problem_turn("x" * 5_000)
        call = _ScriptedEndpointCall(
            first,
            _reported_problem_turn(REPORTED_MESSAGE),
        )

        outcome = await _processor(
            _endpoint("only", call),
            _RecordingGenerator(),
        ).process(_request(), progress=_RecordingProgress())

        self.assertEqual(outcome.reported_message, REPORTED_MESSAGE)
        self.assertEqual(len(call.prompts), 2)
        self.assertEqual(call.prompts[1][3], first.assistant_message)

    async def test_assistant_smiles_is_repaired_before_execution(self) -> None:
        value = _semantic_input() | {"smiles": "CCO"}
        first = _submitted_turn(value)
        call = _ScriptedEndpointCall(
            first,
            _submitted_turn(_semantic_input(), call_id="call-2"),
        )
        generator = _RecordingGenerator()
        progress = _RecordingProgress()

        outcome = await _processor(
            _endpoint("only", call),
            generator,
        ).process(_request(), progress=progress)

        self.assertIs(type(outcome), AnalysisSucceeded)
        self.assertEqual(len(call.prompts), 2)
        self.assertEqual(call.prompts[1][3], first.assistant_message)
        self.assertEqual(
            generator.calls,
            [
                (
                    Client1HNmrInput.from_json_dict(_semantic_input()),
                    GenerationIntent(),
                    "e01-test-attempt",
                )
            ],
        )
        self.assertEqual(
            progress.phases,
            [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING],
        )

    async def test_runner_failure_channel_does_not_capture_reporter_errors(
        self,
    ) -> None:
        class BrokenProgress(_RecordingProgress):
            async def report(self, phase: AttemptProgressPhase, /) -> None:
                await super().report(phase)
                if phase is AttemptProgressPhase.RUNNING:
                    raise RunnerRequestIndeterminate()

        progress = BrokenProgress()
        generator = _RecordingGenerator()
        with self.assertRaises(RunnerRequestIndeterminate):
            await _processor(
                _endpoint(
                    "only",
                    _ScriptedEndpointCall(_submitted_turn(_semantic_input())),
                ),
                generator,
            ).process(_request(), progress=progress)

        self.assertEqual(
            progress.phases,
            [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING],
        )
        self.assertEqual(generator.calls, [])

    async def test_runner_terminal_outcomes_map_without_policy_injection(self) -> None:
        cases = (
            (
                RunnerTerminalOutcome.REQUEST_REJECTED,
                ClassifiedAnalysisFailure,
                "runner_request_rejected",
            ),
            (
                RunnerTerminalOutcome.EXECUTION_FAILED,
                ClassifiedAnalysisFailure,
                "runner_execution_failed",
            ),
            (RunnerRequestIndeterminate(), AnalysisIndeterminate, None),
        )
        for runner_outcome, expected_type, expected_code in cases:
            with self.subTest(runner_outcome=runner_outcome):
                call = _ScriptedEndpointCall(_submitted_turn(_semantic_input()))
                generator = _RecordingGenerator(runner_outcome)

                progress = _RecordingProgress()
                outcome = await _processor(
                    _endpoint("only", call),
                    generator,
                ).process(_request(), progress=progress)

                self.assertIs(type(outcome), expected_type)
                if expected_code is not None:
                    self.assertEqual(outcome.kind, expected_code)
                self.assertEqual(
                    progress.phases,
                    [
                        AttemptProgressPhase.PREPARING,
                        AttemptProgressPhase.RUNNING,
                    ],
                )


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
                E01FailureKind.PROVIDER_INPUT_REJECTED.value
            )
        )
        forwarded = policy.resolve(
            ClassifiedAnalysisFailure(
                E01FailureKind.REPORTED_INPUT_PROBLEM.value,
                REPORTED_MESSAGE,
            )
        )

        self.assertIs(type(fixed), AnalysisFailed)
        assert fixed is not None
        self.assertEqual(fixed.failure_code, "input_rejected")
        self.assertEqual(
            fixed.failure_message,
            "The submitted analysis input is not supported.",
        )
        self.assertIs(type(forwarded), AnalysisFailed)
        assert forwarded is not None
        self.assertEqual(forwarded.failure_code, "input_rejected")
        self.assertEqual(forwarded.failure_message, REPORTED_MESSAGE)

    def test_policy_requires_every_e01_failure(self) -> None:
        raw = files("magnet_provider_bindings.e_01_jvae_nmrexp").joinpath(
            "analysis_failure_policy.toml"
        ).read_text(encoding="utf-8")
        incomplete = raw.split("[failures.runner_execution_failed]", 1)[0]

        with self.assertRaisesRegex(ValueError, "cover every E01 failure"):
            parse_e01_analysis_failure_policy(incomplete.encode("utf-8"))


def _endpoint(
    configuration_id: str,
    call: _ScriptedEndpointCall,
    *,
    model: str = "scripted-model",
) -> InterpreterEndpoint:
    return InterpreterEndpoint(configuration_id, model, call)


def _processor(
    first_endpoint: InterpreterEndpoint,
    generator: _RecordingGenerator,
    *remaining_endpoints: InterpreterEndpoint,
) -> E01AnalysisProcessor:
    return E01AnalysisProcessor(
        interpreter_endpoints=(first_endpoint, *remaining_endpoints),
        interpretation_timeout_seconds=_INTERPRETATION_TIMEOUT_SECONDS,
        generator=generator,
    )


def _assistant_turn(
    name: str,
    arguments: object,
    *,
    call_id: str = "call-1",
) -> InterpreterTurn:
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
    return InterpreterTurn(
        assistant_message=message,
        invocation=InterpreterToolInvocation(name, arguments),
        tool_call_ids=(call_id,),
    )


def _submitted_turn(value: object, *, call_id: str = "call-1") -> InterpreterTurn:
    return _assistant_turn(
        "submit_interpretation",
        {"value": value},
        call_id=call_id,
    )


def _reported_problem_turn(message: str) -> InterpreterTurn:
    return _assistant_turn("report_input_problem", {"message": message})


def _unknown_turn(call_id: str) -> InterpreterTurn:
    return _assistant_turn("unknown", {}, call_id=call_id)


def _request(specification_text: str | None = None) -> AnalysisRequest:
    if specification_text is None:
        specification_text = _source_text()
    exact_bytes = specification_text.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="e01-test-attempt",
        job_input=VerifiedJobInput(
            job_ref="job:interpreter-test",
            input_fingerprint="sha256:" + sha256(exact_bytes).hexdigest(),
            input_byte_length=len(exact_bytes),
            specification_text=specification_text,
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
