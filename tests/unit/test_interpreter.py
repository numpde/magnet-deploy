"""Check E01's scientific interpretation and failure publication boundaries.

The installed shared interpreter owns generic retries and model scheduling;
provider composition, privacy and cancellation are exercised separately.
"""

from importlib.resources import files
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput, ClientInputError
from provider_core.result_verbosity import ResultVerbosity

from magnet_provider.analysis_contract import AnalysisFailed, AnalysisUnavailable, ClassifiedAnalysisFailure
from magnet_provider.interpreter import InterpretationResult, InterpreterProtocolError, InterpreterTool, _dispatch, require_interpreter_endpoint_identity
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import E01FailureKind, parse_e01_analysis_failure_policy
from magnet_provider_bindings.e_01_jvae_nmrexp.generation_backend import (
    E01GenerationFailed, E01GenerationRejected, E01GenerationTooLarge, E01ModelInputRejected,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import E01AnalysisProcessor, E01InterpretationCapability


def _semantic_input():
    return {
        'atom_counts': {'C': 2, 'H': 6, 'O': 1},
        'nmr': {'solvent': 'CDCl3', 'mhz': 400.0, 'peaks': [{
            'shift_lo': 1.0, 'shift_hi': 1.1, 'integral': 3.0,
            'j_vals': [7.0], 'multiplicity': 'd',
        }]},
    }


class E01InterpretationTests(unittest.TestCase):
    def test_bad_tool_envelope_explains_known_field_presence_without_private_values(self):
        capability = Mock()
        for arguments, expected in (
            ({"value": {"private-scientific-value": "secret"}}, ("value present", "verbosity missing", "extra fields absent")),
            ({"verbosity": "secret", "private-field-name": "secret"}, ("value missing", "verbosity present", "extra fields present")),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(InterpreterProtocolError) as caught:
                    _dispatch(InterpreterTool.SUBMIT_INTERPRETATION, arguments, capability=capability)
                diagnostic = core_failure_diagnostic(caught.exception)
                for fact in expected:
                    self.assertIn(fact, diagnostic)
                    self.assertIn(fact, caught.exception.reason)
                self.assertIn("low, medium, or max", caught.exception.reason)
                self.assertNotIn("private-scientific-value", diagnostic)
                self.assertNotIn("private-field-name", diagnostic)
                self.assertNotIn("secret", diagnostic)
                caught.exception.reason = "private-overwritten-reason"
                self.assertNotIn("private-overwritten-reason", core_failure_diagnostic(caught.exception))
        capability.construct_interpretation.assert_not_called()

    def test_other_protocol_error_text_remains_private(self):
        failure = InterpreterProtocolError("private-scientific-value")
        self.assertNotIn("private-scientific-value", core_failure_diagnostic(failure))

    def test_model_internal_unknown_solvent_is_not_accepted(self):
        value = _semantic_input()
        value['nmr']['solvent'] = 'not_known'
        with self.assertRaises(InterpreterProtocolError) as caught:
            E01InterpretationCapability().construct_interpretation(value)
        self.assertIn('model-internal missing-solvent category', caught.exception.reason)

    def test_smiles_is_not_accepted_as_formula_input(self):
        smiles = 'C' * 5000
        with self.assertRaises(InterpreterProtocolError) as caught:
            E01InterpretationCapability().construct_interpretation(_semantic_input() | {'smiles': smiles})
        self.assertIn(repr(smiles), caught.exception.reason)

    def test_required_measurements_are_not_replaced_with_null(self):
        for field in ('solvent', 'mhz'):
            with self.subTest(field=field):
                value = _semantic_input()
                value['nmr'][field] = None
                with self.assertRaises(ClientInputError) as original:
                    Client1HNmrInput.from_json_dict(value)
                with self.assertRaises(InterpreterProtocolError) as caught:
                    E01InterpretationCapability().construct_interpretation(value)
                self.assertEqual(caught.exception.reason, str(original.exception))
                self.assertIsNone(caught.exception.__cause__)

    def test_endpoint_identity_is_bounded(self):
        require_interpreter_endpoint_identity(configuration_id='only', model='model')
        for configuration_id, model in (('UPPER', 'model'), ('a' * 129, 'model'), ('only', ' ')):
            with self.subTest(configuration_id=configuration_id), self.assertRaises(TypeError):
                require_interpreter_endpoint_identity(configuration_id=configuration_id, model=model)

    def test_installed_prompts_are_present(self):
        for package in ('magnet_provider', 'magnet_provider_bindings.e_01_jvae_nmrexp'):
            prompt = files(package).joinpath('prompts', 'interpreter.md')
            with self.subTest(package=package):
                self.assertTrue(prompt.read_text(encoding='utf-8').strip())

    def test_failure_policy_keeps_caller_and_interpreter_failures_distinct(self):
        raw = files('magnet_provider_bindings.e_01_jvae_nmrexp').joinpath('analysis_failure_policy.toml').read_bytes()
        policy = parse_e01_analysis_failure_policy(raw)
        private = ProviderDiagnosticText('private interpreter evidence')
        exhausted = policy.resolve(ClassifiedAnalysisFailure(E01FailureKind.INTERPRETATION_EXHAUSTED.value, private))
        self.assertEqual(exhausted.failure_code, 'interpretation_failed')
        self.assertNotIn(private, exhausted.failure_message)
        context = policy.resolve(ClassifiedAnalysisFailure(E01FailureKind.INTERPRETATION_CONTEXT_REJECTED.value, private))
        self.assertEqual(context.failure_code, 'interpretation_failed')
        self.assertEqual(context.failure_message, 'The provider could not safely start interpretation.')
        caller = policy.resolve(ClassifiedAnalysisFailure(
            E01FailureKind.PROVIDER_INPUT_REJECTED.value, ProviderDiagnosticText('Cannot prepare input: U+000D.'),
        ))
        self.assertEqual(caller, AnalysisFailed('input_rejected', 'Cannot prepare input: U+000D.'))
        with self.assertRaises(ValueError):
            parse_e01_analysis_failure_policy(raw.split(b'[failures.runner_execution_failed]', 1)[0])


class E01GenerationMappingTests(unittest.IsolatedAsyncioTestCase):
    async def test_execution_failure_retains_admitted_diagnostic(self):
        from magnet_provider.runner_session import RunnerExecutionFailed

        diagnostic = ProviderDiagnosticText('runner execution evidence')
        backend = SimpleNamespace(ensure_ready=AsyncMock(), validate_model_input=AsyncMock(),
                                  generate=AsyncMock(return_value=E01GenerationFailed(diagnostic)), aclose=AsyncMock())
        processor = E01AnalysisProcessor(interpreter_endpoints=object(), interpretation_timeout_seconds=30,
                                         generation_backend=backend)
        value = Client1HNmrInput.from_json_dict(_semantic_input())
        interpretation = InterpretationResult(value, ResultVerbosity.MAX, 'primary', 'model', ('primary',))
        with self.assertRaises(RunnerExecutionFailed) as caught:
            await processor._generate_interpretation(SimpleNamespace(provider_attempt_key='fixture'),
                                                      interpretation, AsyncMock())
        self.assertIs(diagnostic, caught.exception.diagnostic)
        self.assertIsNone(caught.exception.__cause__)
        backend.generate.assert_awaited_once()
        self.assertIs(value, backend.generate.await_args.kwargs['client_input'])
        self.assertIs(ResultVerbosity.MAX, backend.generate.await_args.kwargs['verbosity'])

    async def test_generation_outcomes_preserve_their_owners_and_verbosity(self):
        rejected = ProviderDiagnosticText('runner request evidence')
        for generation, expected_type, kind, diagnostic in (
            (E01GenerationTooLarge(), ClassifiedAnalysisFailure, 'result_too_large', None),
            (E01GenerationRejected(rejected), ClassifiedAnalysisFailure, 'runner_request_rejected', rejected),
            (E01ModelInputRejected(ProviderDiagnosticText('drift')), AnalysisUnavailable, 'runner_admission_changed', None),
        ):
            with self.subTest(generation=type(generation).__name__):
                backend = SimpleNamespace(ensure_ready=AsyncMock(), validate_model_input=AsyncMock(),
                                          generate=AsyncMock(return_value=generation), aclose=AsyncMock())
                processor = E01AnalysisProcessor(interpreter_endpoints=object(), interpretation_timeout_seconds=30,
                                                 generation_backend=backend)
                value = Client1HNmrInput.from_json_dict(_semantic_input())
                interpretation = InterpretationResult(value, ResultVerbosity.MAX, 'primary', 'model', ('primary',))
                outcome = await processor._generate_interpretation(SimpleNamespace(provider_attempt_key='fixture'),
                                                                   interpretation, AsyncMock())
                self.assertIs(type(outcome), expected_type)
                self.assertEqual(outcome.kind, kind)
                if type(outcome) is ClassifiedAnalysisFailure:
                    self.assertEqual(outcome.reported_message, diagnostic)
                self.assertIs(backend.generate.await_args.kwargs['client_input'], value)
                self.assertIs(backend.generate.await_args.kwargs['verbosity'], ResultVerbosity.MAX)
