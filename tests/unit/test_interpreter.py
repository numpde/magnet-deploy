from __future__ import annotations

from hashlib import sha256
import unittest

from magnet_provider.canonical_json import (
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.controller import (
    AnalysisFailed,
    AnalysisIndeterminate,
    AnalysisRequest,
    AnalysisSucceeded,
)
from magnet_provider.e01.processor import (
    E01_ANALYSIS_KIND_REF,
    E01AnalysisProcessor,
    RESULT_SCHEMA_ID,
)
from magnet_provider.interpreter import (
    InterpreterToolInvocation,
    InterpreterTransportError,
)
from magnet_provider.e01.runner_session import (
    GENERATE_FAILED_SCHEMA_ID,
    GENERATE_REJECTED_SCHEMA_ID,
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    validate_generate_response,
)
from magnet_provider.runner_session import (
    RunnerRequestIndeterminate,
    RunnerTerminalOutcome,
)
from magnet_provider.job_input import VerifiedCanonicalJobInput


REPORTED_MESSAGE = "Provide the molecular formula before retrying. Δ"


class _ScriptedInterpreter:
    def __init__(
        self,
        *responses: InterpreterToolInvocation | InterpreterTransportError,
    ) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, bool]] = []

    async def __call__(
        self,
        prompt: str,
        source_text: str,
        repair: bool,
    ) -> InterpreterToolInvocation:
        self.calls.append((prompt, source_text, repair))
        response = self.responses.pop(0)
        if isinstance(response, InterpreterTransportError):
            raise response
        return response


class _RecordingGenerator:
    def __init__(
        self,
        outcome: RunnerTerminalOutcome | RunnerRequestIndeterminate = (
            RunnerTerminalOutcome.SUCCEEDED
        ),
    ) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, object]] = []

    async def generate(
        self,
        *,
        model_input: dict[str, JsonValue],
        seed: int,
        decode: dict[str, JsonValue],
    ) -> tuple[RunnerTerminalOutcome, dict[str, JsonValue]]:
        request: dict[str, JsonValue] = {
            "decode": decode,
            "model_input": model_input,
            "request_id": 1,
            "schema_id": GENERATE_REQUEST_SCHEMA_ID,
            "seed": seed,
        }
        self.calls.append(request)
        if isinstance(self.outcome, RunnerRequestIndeterminate):
            raise self.outcome
        if self.outcome is RunnerTerminalOutcome.SUCCEEDED:
            response: dict[str, JsonValue] = {
                "branch": "nmr",
                "candidates": [
                    {"text": "C", "token_ids": [7], "tokens": ["C"]}
                    for _ in range(10)
                ],
                "decode": decode,
                "model_input": model_input,
                "request_id": 1,
                "schema_id": GENERATE_RESPONSE_SCHEMA_ID,
                "seed": seed,
            }
        else:
            response = {
                "request_id": 1,
                "schema_id": (
                    GENERATE_REJECTED_SCHEMA_ID
                    if self.outcome is RunnerTerminalOutcome.REQUEST_REJECTED
                    else GENERATE_FAILED_SCHEMA_ID
                ),
            }
        validated = validate_generate_response(
            response,
            request,
        )
        if validated != self.outcome:
            raise AssertionError("scripted runner outcome drifted")
        return self.outcome, response


class InterpreterWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_provider_envelope_stops_before_interpretation(self) -> None:
        interpreter = _ScriptedInterpreter()
        generator = _RecordingGenerator()
        invalid_input = canonical_json_bytes(
            {
                "schema_id": "nmr.job.specification.v1",
                "specification": {},
            }
        )

        processor = _processor(interpreter, generator)
        outcome = await processor.process(_request(invalid_input))

        self.assertEqual(processor.identity.analysis_kind_ref, E01_ANALYSIS_KIND_REF)
        self.assertEqual(outcome.failure_code, "invalid_provider_input")
        self.assertEqual(interpreter.calls, [])
        self.assertEqual(generator.calls, [])

    async def test_reported_problem_is_one_call_and_reaches_processor_unchanged(
        self,
    ) -> None:
        interpreter = _ScriptedInterpreter(
            InterpreterToolInvocation(
                "report_input_problem",
                {"message": REPORTED_MESSAGE},
            )
        )
        generator = _RecordingGenerator()

        outcome = await _processor(interpreter, generator).process(_request())

        self.assertEqual(
            outcome,
            AnalysisFailed("interpretation_rejected", REPORTED_MESSAGE),
        )
        self.assertEqual(len(interpreter.calls), 1)
        self.assertEqual(generator.calls, [])

    async def test_protocol_failure_has_one_bounded_repair(self) -> None:
        interpreter = _ScriptedInterpreter(
            InterpreterToolInvocation("unknown", {}),
            InterpreterToolInvocation("unknown", {}),
        )
        generator = _RecordingGenerator()

        outcome = await _processor(interpreter, generator).process(_request())

        self.assertEqual(outcome.failure_code, "interpretation_unavailable")
        self.assertEqual(len(interpreter.calls), 2)
        self.assertFalse(interpreter.calls[0][2])
        self.assertTrue(interpreter.calls[1][2])
        self.assertEqual(generator.calls, [])

    async def test_transport_failure_stops_without_repair(self) -> None:
        interpreter = _ScriptedInterpreter(InterpreterTransportError())
        generator = _RecordingGenerator()

        outcome = await _processor(interpreter, generator).process(_request())

        self.assertEqual(outcome.failure_code, "interpretation_unavailable")
        self.assertEqual(len(interpreter.calls), 1)
        self.assertFalse(interpreter.calls[0][2])
        self.assertEqual(generator.calls, [])

    async def test_repaired_submission_runs_one_attributable_generation(self) -> None:
        interpreter = _ScriptedInterpreter(
            InterpreterToolInvocation("submit_interpretation", {"value": {}}),
            InterpreterToolInvocation(
                "submit_interpretation",
                {"value": _semantic_input()},
            ),
        )
        generator = _RecordingGenerator()

        outcome = await _processor(interpreter, generator).process(_request())

        self.assertIsInstance(outcome, AnalysisSucceeded)
        self.assertEqual(len(interpreter.calls), 2)
        self.assertEqual(len(generator.calls), 1)
        result = parse_canonical_json_bytes(outcome.canonical_result)
        self.assertEqual(outcome.result_schema_id, RESULT_SCHEMA_ID)
        self.assertEqual(
            set(result),
            {
                "branch",
                "candidates",
                "decode",
                "model_input",
                "provider_attempt_key",
                "schema_id",
                "seed",
            },
        )
        self.assertEqual(result["schema_id"], RESULT_SCHEMA_ID)
        self.assertEqual(result["provider_attempt_key"], "e01-test-attempt")
        self.assertEqual(result["seed"], 5_566_936_247_845_085_088)
        self.assertEqual(
            result["decode"],
            {
                "do_sample": True,
                "max_new_tokens": 96,
                "min_new_tokens": 1,
                "num_beams": 1,
                "num_return_sequences": 10,
                "temperature": "0.9",
                "top_k": None,
                "top_p": "0.95",
                "use_cache": True,
            },
        )
        self.assertEqual(
            result["model_input"],
            {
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
            },
        )
        self.assertEqual(result["candidates"][0]["index"], 0)

    async def test_repaired_response_can_report_the_input_problem(self) -> None:
        interpreter = _ScriptedInterpreter(
            InterpreterToolInvocation("unknown", {}),
            InterpreterToolInvocation(
                "report_input_problem",
                {"message": REPORTED_MESSAGE},
            ),
        )
        generator = _RecordingGenerator()

        outcome = await _processor(interpreter, generator).process(_request())

        self.assertEqual(
            outcome,
            AnalysisFailed("interpretation_rejected", REPORTED_MESSAGE),
        )
        self.assertEqual([call[2] for call in interpreter.calls], [False, True])
        self.assertEqual(generator.calls, [])

    async def test_invalid_reported_message_is_repaired_not_truncated(self) -> None:
        interpreter = _ScriptedInterpreter(
            InterpreterToolInvocation(
                "report_input_problem",
                {"message": "x" * 5_000},
            ),
            InterpreterToolInvocation(
                "report_input_problem",
                {"message": REPORTED_MESSAGE},
            ),
        )

        outcome = await _processor(interpreter, _RecordingGenerator()).process(
            _request()
        )

        self.assertEqual(outcome.failure_message, REPORTED_MESSAGE)
        self.assertEqual(len(interpreter.calls), 2)

    async def test_valid_but_unsupported_smiles_is_not_retried_or_executed(
        self,
    ) -> None:
        value = _semantic_input() | {"smiles": "CCO"}
        interpreter = _ScriptedInterpreter(
            InterpreterToolInvocation(
                "submit_interpretation",
                {"value": value},
            )
        )
        generator = _RecordingGenerator()

        outcome = await _processor(interpreter, generator).process(_request())

        self.assertEqual(outcome.failure_code, "interpretation_rejected")
        self.assertEqual(len(interpreter.calls), 1)
        self.assertEqual(generator.calls, [])

    async def test_runner_terminal_outcomes_map_without_policy_injection(self) -> None:
        cases = (
            (
                RunnerTerminalOutcome.REQUEST_REJECTED,
                AnalysisFailed,
                "model_request_rejected",
            ),
            (
                RunnerTerminalOutcome.EXECUTION_FAILED,
                AnalysisFailed,
                "model_execution_failed",
            ),
            (RunnerRequestIndeterminate(), AnalysisIndeterminate, None),
        )
        for runner_outcome, expected_type, expected_code in cases:
            with self.subTest(runner_outcome=runner_outcome):
                interpreter = _ScriptedInterpreter(
                    InterpreterToolInvocation(
                        "submit_interpretation",
                        {"value": _semantic_input()},
                    )
                )
                generator = _RecordingGenerator(runner_outcome)

                outcome = await _processor(interpreter, generator).process(_request())

                self.assertIs(type(outcome), expected_type)
                if expected_code is not None:
                    self.assertEqual(outcome.failure_code, expected_code)


def _processor(
    interpreter: _ScriptedInterpreter,
    generator: _RecordingGenerator,
) -> E01AnalysisProcessor:
    return E01AnalysisProcessor(
        system_prompt="runtime-injected prompt",
        interpreter_call=interpreter,
        generator=generator,
    )


def _request(canonical_input: bytes | None = None) -> AnalysisRequest:
    if canonical_input is None:
        canonical_input = canonical_json_bytes(
            {
                "schema_id": "nmr.job.specification.v1",
                "specification": {
                    "contract_ref": "magnet.e01.freeform.v1",
                    "text": "unassigned proton NMR description",
                },
            }
        )
    return AnalysisRequest(
        provider_attempt_key="e01-test-attempt",
        job_input=VerifiedCanonicalJobInput(
            job_ref="job:interpreter-test",
            input_fingerprint="sha256:" + sha256(canonical_input).hexdigest(),
            input_byte_length=len(canonical_input),
            canonical_input=canonical_input,
        ),
    )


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
