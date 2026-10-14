from __future__ import annotations

from collections.abc import Awaitable, Callable
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch, sentinel

from magnet.stairway.e_02_ch_nmrexp.client_input import (
    ClientInputError,
    ClientNmrInput,
)

from magnet_provider.analysis_contract import (
    AnalysisFailed,
    AnalysisIndeterminate,
    AnalysisRequest,
    AnalysisSucceeded,
    AnalysisUnavailable,
    ClassifiedAnalysisFailure,
)
from magnet_provider.attempt_outcome import prepare_attempt_fail
from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.interpreter import (
    InterpretationResult,
    InterpreterToolInvocation,
    InterpreterTurn,
    InterpreterProtocolError,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider.job_input import VerifiedJobInput
from magnet_provider.analysis_implementation import (
    AnalysisImplementationPreparationError,
)
from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider_bindings.e_02_ch_nmrexp import binding as combined_binding
from magnet_provider_bindings.e_02_ch_nmrexp.analysis_failure_policy import (
    FailureKind,
    parse_analysis_failure_policy,
)
from magnet_provider_bindings.e_02_ch_nmrexp.binding import (
    IMPLEMENTATION,
    prepare_binding,
)
from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v1 import (
    MAXIMUM_DOCUMENT_BYTES,
    parse_binding_config_v1,
)
from magnet_provider_bindings.e_02_ch_nmrexp.binding_policy import (
    BindingConfig,
    InterpreterPolicy,
    RunnerPolicy,
)
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import (
    GeneratedCandidate,
    GenerationExecutionFailed,
    GenerationInputRejected,
    GenerationIndeterminate,
    GenerationSucceeded,
    GenerationRequestRejected,
    require_generation_backend,
)
from magnet_provider_bindings.e_02_ch_nmrexp.processor import (
    AnalysisProcessor,
    InterpretationCapability,
    REPORT_INPUT_PROBLEM_DESCRIPTION,
    REQUIRED_NUCLEI,
    RESULT_SCHEMA_ID,
    SUBMIT_INTERPRETATION_DESCRIPTION,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA,
)
from magnet_provider_bindings.e_02_ch_nmrexp.provider_input import (
    MAX_PROVIDER_INPUT_TEXT_BYTES,
    SourceTextError,
    admit_source_text,
)
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import (
    encode_model_input,
)


_MODULE = "magnet_provider_bindings.e_02_ch_nmrexp.processor"
_BINDING_MODULE = "magnet_provider_bindings.e_02_ch_nmrexp.binding"
_RUNTIME_MODULE = "magnet_provider.openai_chat_generation_runtime"


class _Backend:
    def __init__(self, result: object, *, validation: object = None) -> None:
        self.result = result
        self.validation = validation
        self.calls: list[tuple[ClientNmrInput, str]] = []
        self.validated: list[ClientNmrInput] = []

    async def ensure_ready(self) -> None:
        return None

    async def validate_model_input(
        self,
        *,
        client_input: ClientNmrInput,
    ) -> object:
        self.validated.append(client_input)
        if type(self.validation) is list:
            return self.validation.pop(0)
        if isinstance(self.validation, BaseException):
            raise self.validation
        return self.validation

    async def generate(
        self,
        *,
        client_input: ClientNmrInput,
        provider_attempt_key: str,
    ) -> object:
        self.calls.append((client_input, provider_attempt_key))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    async def aclose(self) -> None:
        return None


class _Progress:
    def __init__(self) -> None:
        self.phases: list[AttemptProgressPhase] = []

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        self.phases.append(phase)

    async def report_condition(self, _condition_code: str | None, /) -> None:
        raise AssertionError("condition reporting was not expected")


class SourceTextAdmissionTests(unittest.TestCase):
    def test_retains_exact_freeform_text(self) -> None:
        text = "  Formula: C₂H₆O\n\t1H and 13C data  "

        self.assertIs(admit_source_text(text), text)

    def test_rejects_only_bounded_text_policy_violations(self) -> None:
        cases = (
            (None, "invalid_text"),
            ("", "invalid_text"),
            ("a" * (MAX_PROVIDER_INPUT_TEXT_BYTES + 1), "text_too_large"),
            ("private\x00value", "text_contains_forbidden_character"),
            ("private\rvalue", "text_contains_forbidden_character"),
            ("private\N{ZERO WIDTH SPACE}value", "text_contains_forbidden_character"),
        )
        for value, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(SourceTextError) as raised:
                    admit_source_text(value)  # type: ignore[arg-type]
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn("private", str(raised.exception))

    def test_byte_limit_is_inclusive(self) -> None:
        text = "é" * (MAX_PROVIDER_INPUT_TEXT_BYTES // 2)

        self.assertIs(admit_source_text(text), text)
        with self.assertRaises(SourceTextError) as raised:
            admit_source_text(text + "é")
        self.assertEqual(raised.exception.reason, "text_too_large")


class GenerationPortTests(unittest.TestCase):
    def test_validator_retains_the_exact_backend_without_invocation(self) -> None:
        backend = _Backend(GenerationRequestRejected("runner rejected"))

        self.assertIs(require_generation_backend(backend), backend)
        self.assertEqual(backend.calls, [])

    def test_validator_requires_each_callable_port(self) -> None:
        for port in ("ensure_ready", "validate_model_input", "generate", "aclose"):
            for defect in ("missing", "noncallable"):
                backend = SimpleNamespace(
                    ensure_ready=lambda: None,
                    validate_model_input=lambda: None,
                    generate=lambda: None,
                    aclose=lambda: None,
                )
                if defect == "missing":
                    delattr(backend, port)
                else:
                    setattr(backend, port, None)
                with self.subTest(port=port, defect=defect):
                    with self.assertRaisesRegex(TypeError, rf"{port} must be callable"):
                        require_generation_backend(backend)

    def test_success_carrier_rejects_malformed_semantic_evidence(self) -> None:
        candidate = GeneratedCandidate("CCO")
        valid = {
            "candidates": (candidate,),
            "decode": {},
            "model_input": {},
            "seed": 0,
        }
        defects = (
            valid | {"candidates": ()},
            valid | {"candidates": [candidate]},
            valid | {"candidates": (object(),)},
            valid | {"decode": []},
            valid | {"model_input": []},
            valid | {"seed": True},
            valid | {"seed": -1},
        )
        for arguments in defects:
            with self.subTest(arguments=arguments):
                with self.assertRaises((TypeError, ValueError)):
                    GenerationSucceeded(**arguments)  # type: ignore[arg-type]


class InterpretationCapabilityTests(unittest.TestCase):
    def test_submit_interpretation_schema_exposes_the_combined_nmr_shape(
        self,
    ) -> None:
        schema = SUBMIT_INTERPRETATION_VALUE_SCHEMA
        self.assertCountEqual(schema["required"], ["atom_inventory", "nmr"])
        self.assertIs(schema["additionalProperties"], False)
        properties = schema["properties"]
        atom = properties["atom_inventory"]
        self.assertEqual(atom["minItems"], 1)
        atom_item = atom["items"]
        self.assertCountEqual(
            atom_item["required"],
            ["atomic_number", "isotope", "formal_charge", "count"],
        )
        self.assertIs(atom_item["additionalProperties"], False)
        atomic_number = atom_item["properties"]["atomic_number"]
        self.assertEqual(
            (atomic_number["minimum"], atomic_number["maximum"]),
            (1, 118),
        )
        self.assertEqual(
            atom_item["properties"]["isotope"],
            {"type": "integer", "minimum": 0},
        )
        self.assertEqual(
            atom_item["properties"]["count"],
            {"type": "integer", "minimum": 1},
        )
        nmr = properties["nmr"]
        self.assertCountEqual(nmr["required"], REQUIRED_NUCLEI)
        self.assertEqual(set(nmr["properties"]), set(REQUIRED_NUCLEI))
        self.assertIs(nmr["additionalProperties"], False)
        for nucleus in REQUIRED_NUCLEI:
            spectrum = nmr["properties"][nucleus]
            self.assertCountEqual(
                spectrum["required"],
                ["solvent", "mhz", "peaks"],
            )
            self.assertIs(spectrum["additionalProperties"], False)
            self.assertCountEqual(
                spectrum["properties"]["mhz"]["type"],
                ["number", "null"],
            )
            solvent = spectrum["properties"]["solvent"]
            self.assertCountEqual(solvent["type"], ["string", "null"])
            self.assertIn(None, solvent["enum"])
            self.assertNotIn("not_known", solvent["enum"])
            peaks = spectrum["properties"]["peaks"]
            self.assertEqual(peaks["minItems"], 1)
            self.assertCountEqual(
                peaks["items"]["required"],
                [
                    "shift_lo",
                    "shift_hi",
                    "integral",
                    "j_vals",
                    "multiplicity",
                ],
            )
            self.assertIs(peaks["items"]["additionalProperties"], False)
            peak_properties = peaks["items"]["properties"]
            self.assertCountEqual(
                peak_properties["shift_lo"]["type"],
                ["number", "null"],
            )
            self.assertEqual(
                peak_properties["j_vals"]["items"],
                {
                    "anyOf": [
                        {"type": "number", "exclusiveMaximum": 0},
                        {"type": "number", "exclusiveMinimum": 0},
                        {"type": "null"},
                    ]
                },
            )

    def test_report_description_covers_empty_spectra_and_unsupported_values(
        self,
    ) -> None:
        self.assertIn(
            "required nonempty peak list",
            REPORT_INPUT_PROBLEM_DESCRIPTION,
        )
        self.assertIn(
            "cannot be represented by the schema",
            REPORT_INPUT_PROBLEM_DESCRIPTION,
        )

    def test_constructs_exact_input_only_when_both_nuclei_are_present(self) -> None:
        semantic_input = _semantic_input()

        result = InterpretationCapability().construct_interpretation(
            semantic_input
        )

        self.assertEqual(result, ClientNmrInput.from_json_dict(semantic_input))
        self.assertEqual(
            tuple(spectrum.nucleus for spectrum in result.spectra),
            REQUIRED_NUCLEI,
        )

    def test_implicit_hydrogen_is_rejected_without_mutating_input(self) -> None:
        value = _semantic_input()
        hydrogen = {"atomic_number": 1, "isotope": 0, "formal_charge": 0, "count": 6}
        value["atom_inventory"].append(hydrogen)
        with self.assertRaisesRegex(InterpreterProtocolError, "hydrogen is implicit"):
            InterpretationCapability().construct_interpretation(value)
        self.assertEqual(value["atom_inventory"][-1], hydrogen)

    def test_labelled_and_charged_hydrogen_remain_explicit(self) -> None:
        for isotope, charge in ((1, 0), (2, 0), (3, 0), (0, 1), (0, -1)):
            with self.subTest(isotope=isotope, charge=charge):
                value = _semantic_input()
                value["atom_inventory"].append({"atomic_number": 1, "isotope": isotope,
                                                "formal_charge": charge, "count": 1})
                result = InterpretationCapability().construct_interpretation(value)
                self.assertEqual(result, ClientNmrInput.from_json_dict(value))

    def test_zero_j_coupling_is_protocol_evidence(self) -> None:
        value = _semantic_input()
        value["nmr"]["1H"]["peaks"][0]["j_vals"] = [0.0]
        with self.assertRaises(ClientInputError) as rejected:
            ClientNmrInput.from_json_dict(value)

        with self.assertRaises(InterpreterProtocolError) as raised:
            InterpretationCapability().construct_interpretation(value)

        expected = str(rejected.exception)
        self.assertEqual(raised.exception.reason, expected)
        self.assertIsNone(raised.exception.__cause__)

    def test_missing_required_spectrum_is_protocol_evidence(self) -> None:
        for missing in REQUIRED_NUCLEI:
            value = _semantic_input()
            del value["nmr"][missing]
            with self.subTest(missing=missing):
                with self.assertRaises(InterpreterProtocolError) as raised:
                    InterpretationCapability().construct_interpretation(value)
                submitted = tuple(
                    nucleus for nucleus in REQUIRED_NUCLEI if nucleus != missing
                )
                expected = (
                    "submit_interpretation is missing required NMR "
                    f"spectra, but submitted nuclei = {submitted!r}, "
                    f"missing nuclei = {(missing,)!r}"
                )
                self.assertEqual(raised.exception.reason, expected)

    def test_model_internal_unknown_solvents_are_protocol_evidence(self) -> None:
        for nuclei in (("1H",), ("13C",), REQUIRED_NUCLEI):
            with self.subTest(nuclei=nuclei):
                value = _semantic_input()
                for nucleus in nuclei:
                    value["nmr"][nucleus]["solvent"] = "not_known"

                with self.assertRaises(InterpreterProtocolError) as raised:
                    InterpretationCapability().construct_interpretation(value)

                submitted = tuple(
                    (nucleus, "not_known") for nucleus in nuclei
                )
                expected = (
                    "submit_interpretation requires null when a solvent "
                    "is unknown, but submitted model-internal solvent values "
                    f"= {submitted!r}"
                )
                self.assertEqual(raised.exception.reason, expected)

    def test_malformed_interpretation_is_protocol_evidence(self) -> None:
        malformed = _semantic_input() | {"extra": True}
        with self.assertRaises(ClientInputError) as rejected:
            ClientNmrInput.from_json_dict(malformed)

        with self.assertRaises(InterpreterProtocolError) as raised:
            InterpretationCapability().construct_interpretation(malformed)

        expected = str(rejected.exception)
        self.assertEqual(raised.exception.reason, expected)
        self.assertIsNone(raised.exception.__cause__)

class AnalysisProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def test_admission_reason_reaches_terminal_bytes_before_interpretation(self):
        backend = _Backend(sentinel.unused)
        with patch(f"{_MODULE}.interpret", new=AsyncMock()) as interpret:
            outcome = await _processor(backend).process(_request("source\rtext"), progress=_Progress())
        interpret.assert_not_awaited()
        self.assertEqual(backend.calls, [])
        policy = IMPLEMENTATION.parse_failure_policy(IMPLEMENTATION.failure_policy_path.read_bytes())
        publication = policy.resolve(outcome)
        command = prepare_attempt_fail(
            execution_attempt_ref="execution_attempt:sha256:" + "a" * 64,
            failure_code=publication.failure_code, failure_message=publication.failure_message,
        )
        document = parse_canonical_json_bytes(command.canonical_body)
        self.assertEqual(document["failure_code"], "input_rejected")
        self.assertIn("U+000D", document["failure_message"])
        self.assertIn("position 7", document["failure_message"])
        self.assertNotIn("source", document["failure_message"])

    async def test_success_preserves_interpretation_and_execution_evidence(
        self,
    ) -> None:
        model_input = _client_input()
        generation = GenerationSucceeded(
            candidates=(GeneratedCandidate("CCO"), GeneratedCandidate("COC")),
            decode={"num_return_sequences": 2},
            model_input=encode_model_input(model_input),
            seed=41,
        )
        backend = _Backend(generation)
        progress = _Progress()
        interpretation = InterpretationResult(
            value=model_input,
            configuration_id="primary",
            model="interpreter-model",
            attempted_configuration_ids=("primary",),
        )

        with patch(
            f"{_MODULE}.interpret",
            new=AsyncMock(return_value=interpretation),
        ):
            outcome = await _processor(backend).process(
                _request(),
                progress=progress,
            )

        self.assertIs(type(outcome), AnalysisSucceeded)
        result = parse_canonical_json_bytes(outcome.canonical_result)
        self.assertEqual(outcome.result_schema_id, RESULT_SCHEMA_ID)
        self.assertEqual(
            result["candidates"],
            [
                {"index": 0, "smiles": "CCO"},
                {"index": 1, "smiles": "COC"},
            ],
        )
        self.assertNotIn("tokens", outcome.canonical_result.decode("utf-8"))
        self.assertNotIn("token_ids", outcome.canonical_result.decode("utf-8"))
        self.assertEqual(
            result["interpretation"],
            {
                "attempted_configuration_ids": ["primary"],
                "configuration_id": "primary",
                "model": "interpreter-model",
            },
        )
        self.assertEqual(backend.calls, [(model_input, "e02-test-attempt")])
        self.assertEqual(
            progress.phases,
            [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING],
        )

    async def test_generation_terminal_vocabulary_maps_without_retry_policy(
        self,
    ) -> None:
        cases = (
            (
                GenerationInputRejected(
                    ProviderDiagnosticText("Cannot prepare model input: rejected.")
                ),
                AnalysisUnavailable("runner_admission_changed"),
            ),
            (
                GenerationRequestRejected("runner request evidence"),
                ClassifiedAnalysisFailure(
                    "runner_request_rejected", "runner request evidence"
                ),
            ),
            (
                GenerationExecutionFailed("runner execution evidence"),
                ClassifiedAnalysisFailure(
                    "runner_execution_failed", "runner execution evidence"
                ),
            ),
            (GenerationIndeterminate(), AnalysisIndeterminate()),
        )
        interpretation = InterpretationResult(
            value=_client_input(),
            configuration_id="primary",
            model="interpreter-model",
            attempted_configuration_ids=("primary",),
        )
        for generation, expected in cases:
            with self.subTest(generation=generation), patch(
                f"{_MODULE}.interpret",
                new=AsyncMock(return_value=interpretation),
            ):
                outcome = await _processor(_Backend(generation)).process(
                    _request(),
                    progress=_Progress(),
                )
            self.assertEqual(outcome, expected)

    async def test_exhausted_model_input_repair_never_starts_generation(
        self,
    ) -> None:
        diagnostics = [
            ProviderDiagnosticText(
                f"Cannot prepare model input: correction {index} was rejected."
            )
            for index in range(1, 4)
        ]
        backend = _Backend(
            GenerationExecutionFailed("generation was not expected"),
            validation=[GenerationInputRejected(value) for value in diagnostics],
        )
        prompts: list[list[dict[str, object]]] = []

        async def endpoint(prompt: list[dict[str, object]]) -> InterpreterTurn:
            prompts.append(prompt)
            call_id = f"call-{len(prompts)}"
            return InterpreterTurn(
                assistant_message={
                    "role": "assistant",
                    "tool_calls": [{"id": call_id}],
                },
                invocation=InterpreterToolInvocation(
                    "submit_interpretation",
                    {"value": _semantic_input()},
                ),
                tool_call_ids=(call_id,),
            )

        progress = _Progress()
        outcome = await _processor(backend, endpoint=endpoint).process(
            _request(),
            progress=progress,
        )

        self.assertEqual(
            outcome,
            ClassifiedAnalysisFailure("model_input_rejected", diagnostics[-1]),
        )
        self.assertEqual(len(prompts), 3)
        self.assertEqual(backend.validated, [_client_input()] * 3)
        self.assertEqual(backend.calls, [])
        self.assertEqual(progress.phases, [AttemptProgressPhase.PREPARING])
        repair_messages = prompts[-1][3:]
        self.assertEqual(
            [message["role"] for message in repair_messages],
            ["assistant", "tool", "user", "assistant", "tool", "user"],
        )
        self.assertEqual(
            [
                message["content"]
                for message in repair_messages
                if message["role"] == "tool"
            ],
            diagnostics[:2],
        )
        policy = parse_analysis_failure_policy(
            IMPLEMENTATION.failure_policy_path.read_bytes()
        )
        self.assertEqual(
            policy.resolve(outcome),
            AnalysisFailed("input_rejected", diagnostics[-1]),
        )


class BindingContractTests(unittest.TestCase):
    def test_static_implementation_identity_is_complete(self) -> None:
        self.assertEqual(IMPLEMENTATION.identity.implementation_ref, "e02")
        self.assertEqual(
            IMPLEMENTATION.identity.analysis_kind_ref,
            "mol_from_1h_13c_formula",
        )
        self.assertEqual(IMPLEMENTATION.result_schema_id, RESULT_SCHEMA_ID)
        self.assertEqual(
            IMPLEMENTATION.runner_requirement.runner_contract_id,
            "magnet.e02.runner.v1",
        )

    def test_example_configuration_and_failure_policy_are_complete(self) -> None:
        parse_binding_config_v1(
            Path(
                "/reviewed-root/models/e_02_ch_nmrexp/provider/e02.toml.example"
            ).read_bytes()
        )
        policy = parse_analysis_failure_policy(
            IMPLEMENTATION.failure_policy_path.read_bytes()
        )
        self.assertEqual(
            tuple(rule.kind for rule in policy.rules),
            tuple(kind.value for kind in FailureKind),
        )
        diagnostic = "exact runner evidence"
        self.assertEqual(
            policy.resolve(
                ClassifiedAnalysisFailure(
                    FailureKind.RUNNER_REQUEST_REJECTED.value,
                    diagnostic,
                )
            ),
            AnalysisFailed("runner_request_rejected", diagnostic),
        )
        self.assertEqual(
            policy.resolve(
                ClassifiedAnalysisFailure(
                    FailureKind.RUNNER_EXECUTION_FAILED.value,
                    diagnostic,
                )
            ),
            AnalysisFailed("runner_execution_failed", diagnostic),
        )

    def test_policy_rejects_invalid_timeout_envelopes(self) -> None:
        for startup, request in (
            (True, 300),
            (0, 300),
            (46, 300),
            (45, float("inf")),
        ):
            with self.subTest(startup=startup, request=request):
                with self.assertRaises(ValueError):
                    RunnerPolicy(
                        startup_timeout_seconds=startup,
                        request_timeout_seconds=request,
                    )
        with self.assertRaises(ValueError):
            InterpreterPolicy(
                call_policy=OpenAIChatCallPolicy(
                    request_timeout_seconds=25,
                    turn_timeout_seconds=60,
                ),
                interpretation_timeout_seconds=float("inf"),
            )

    def test_implementation_reads_its_own_binding_document(self) -> None:
        raw = Path(
            "/reviewed-root/models/e_02_ch_nmrexp/provider/e02.toml.example"
        ).read_bytes()
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=raw,
        ) as read, patch.object(
            combined_binding,
            "_endpoint_specs",
            return_value=(sentinel.endpoint,),
        ):
            IMPLEMENTATION.prepare()

        read.assert_called_once_with(
            Path("/run/config/magnet-provider/implementations/e02.toml"),
            maximum_bytes=MAXIMUM_DOCUMENT_BYTES,
        )

    def test_invalid_private_configuration_is_bounded(self) -> None:
        private = b'private_path = "/secret/config.toml"'
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=private,
        ):
            with self.assertRaises(
                AnalysisImplementationPreparationError
            ) as raised:
                IMPLEMENTATION.prepare()

        self.assertEqual(raised.exception.stage, "binding_config")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn("secret", str(raised.exception))


class BindingActivationTests(unittest.IsolatedAsyncioTestCase):
    async def test_activation_uses_the_prepared_snapshot_and_owned_resources(
        self,
    ) -> None:
        config = _binding_config()
        specs = (sentinel.endpoint_spec,)
        http = Mock(aclose=AsyncMock())
        endpoints = Mock(
            endpoints=(sentinel.endpoint,),
            join_response_releases=AsyncMock(),
        )
        backend = Mock(
            ensure_ready=AsyncMock(),
            generate=AsyncMock(),
            aclose=AsyncMock(),
        )
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=specs,
        ), patch(
            f"{_BINDING_MODULE}.UnixRunnerBackend",
            return_value=backend,
        ) as open_backend:
            prepared = prepare_binding(config)
            open_backend.assert_not_called()
            runtime = prepared.construct_owner()
            open_backend.assert_not_called()
            with patch(
                f"{_RUNTIME_MODULE}.httpx.AsyncClient",
                return_value=http,
            ), patch(
                f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
                return_value=endpoints,
            ) as bind_endpoints:
                processor = prepared.activate_owner(runtime)

        self.assertIs(type(processor), AnalysisProcessor)
        open_backend.assert_called_once_with(
            socket_path="/run/magnet/implementations/e02/runner.sock",
            startup_timeout=45.0,
            request_timeout=300.0,
        )
        bind_endpoints.assert_called_once_with(
            specs,
            config.interpreter.call_policy,
            http_client=http,
            submit_interpretation_description=(
                SUBMIT_INTERPRETATION_DESCRIPTION
            ),
            submit_interpretation_value_schema=(
                SUBMIT_INTERPRETATION_VALUE_SCHEMA
            ),
            report_input_problem_description=(
                REPORT_INPUT_PROBLEM_DESCRIPTION
            ),
        )
        await runtime.aclose()
        backend.aclose.assert_awaited_once_with()

    async def test_processor_failure_leaves_acquired_resources_closable(
        self,
    ) -> None:
        config = _binding_config()
        http = Mock(aclose=AsyncMock())
        endpoints = Mock(
            endpoints=(sentinel.endpoint,),
            join_response_releases=AsyncMock(),
        )
        backend = Mock(
            ensure_ready=AsyncMock(),
            generate=AsyncMock(),
            aclose=AsyncMock(),
        )
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=(sentinel.endpoint_spec,),
        ), patch(
            f"{_BINDING_MODULE}.UnixRunnerBackend",
            return_value=backend,
        ), patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), patch(
            f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
            return_value=endpoints,
        ), patch(
            f"{_BINDING_MODULE}.AnalysisProcessor",
            side_effect=ValueError("processor invalid"),
        ):
            prepared = prepare_binding(config)
            runtime = prepared.construct_owner()
            with self.assertRaisesRegex(ValueError, "processor invalid"):
                prepared.activate_owner(runtime)

        await runtime.aclose()
        endpoints.join_response_releases.assert_awaited_once_with()
        http.aclose.assert_awaited_once_with()
        backend.aclose.assert_awaited_once_with()

    def test_endpoint_configuration_failure_is_bounded(self) -> None:
        private = "/private/path?api_key=secret\nforged"
        with patch(
            f"{_BINDING_MODULE}.load_openai_chat_endpoint_specs",
            side_effect=ValueError(private),
        ), self.assertRaises(
            AnalysisImplementationPreparationError
        ) as raised:
            combined_binding._endpoint_specs()

        self.assertEqual(raised.exception.stage, "endpoint_specs")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn(private, str(raised.exception))


def _processor(
    backend: _Backend,
    *,
    endpoint: Callable[
        [list[dict[str, object]]],
        Awaitable[InterpreterTurn],
    ]
    | None = None,
) -> AnalysisProcessor:
    async def patched_endpoint(
        _prompt: list[dict[str, object]],
    ) -> InterpreterTurn:
        raise AssertionError("patched interpretation should bypass endpoint")

    from magnet_provider.interpreter import InterpreterEndpoint

    return AnalysisProcessor(
        interpreter_endpoints=(
            InterpreterEndpoint(
                "primary",
                "interpreter-model",
                patched_endpoint if endpoint is None else endpoint,
            ),
        ),
        interpretation_timeout_seconds=1,
        generation_backend=backend,
    )


def _binding_config() -> BindingConfig:
    return BindingConfig(
        runner=RunnerPolicy(
            startup_timeout_seconds=45,
            request_timeout_seconds=300,
        ),
        interpreter=InterpreterPolicy(
            call_policy=OpenAIChatCallPolicy(
                request_timeout_seconds=25,
                turn_timeout_seconds=60,
            ),
            interpretation_timeout_seconds=240,
        ),
    )


def _request(text: str = "molecular formula and both spectra") -> AnalysisRequest:
    raw = text.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="e02-test-attempt",
        job_input=VerifiedJobInput(
            job_ref="job:e02-test",
            input_fingerprint="sha256:" + sha256(raw).hexdigest(),
            input_byte_length=len(raw),
            specification_text=text,
        ),
    )


def _client_input() -> ClientNmrInput:
    return ClientNmrInput.from_json_dict(_semantic_input())


def _semantic_input() -> dict[str, object]:
    peak = {
        "integral": 1.0,
        "j_vals": [],
        "multiplicity": "s",
        "shift_hi": 50.0,
        "shift_lo": 50.0,
    }
    return {
        "atom_inventory": [
            {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2},
            {"atomic_number": 8, "isotope": 0, "formal_charge": 0, "count": 1},
        ],
        "nmr": {
            "1H": {
                "mhz": 400.0,
                "peaks": [peak.copy()],
                "solvent": "CDCl3",
            },
            "13C": {
                "mhz": 100.0,
                "peaks": [peak.copy()],
                "solvent": "CDCl3",
            },
        },
    }


if __name__ == "__main__":
    unittest.main()
