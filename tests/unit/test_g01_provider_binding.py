"""Prove the installed G01 forward binding, not public API activation.

Copy embedded-fixture declaration checks and E01/E02 configuration precedent.
Native terminal/hello preparation proves serialized copy and disclosure limits;
no HTTP delivery, checkpoint inference or deployed lane is exercised here.
"""

from importlib.metadata import distribution
import os
from pathlib import Path
import sys
import tempfile
import threading
import traceback
import unittest
from unittest.mock import patch

from magnet_provider.analysis_contract import AnalysisFailed, ClassifiedAnalysisFailure
from magnet_provider.analysis_implementation import (
    AnalysisImplementationPreparationError,
)
from magnet_provider.attempt_outcome import MAX_CANONICAL_RESULT_BYTES, prepare_attempt_fail
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.provider_hello import (
    MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS, ProviderHelloAnalysisOffering,
    prepare_provider_hello,
)
from magnet_provider.text_provenance import ProviderDiagnosticText
from magnet_provider_bindings.g_01_nmr_forward import binding
from magnet_provider_bindings.g_01_nmr_forward.analysis_failure_policy import (
    parse_analysis_failure_policy,
)
from magnet_provider_bindings.g_01_nmr_forward.binding_config_v1 import (
    BindingConfig, MAXIMUM_DOCUMENT_BYTES, SCHEMA_ID, parse_binding_config_v1,
)
from magnet_runner_contracts.runner_g_01_nmr_forward.identity import RUNNER_CONTRACT_ID, RUNNER_REF


_EXAMPLE = Path("/reviewed-root/models/g_01_nmr_forward/provider/g01.toml.example")
_PRIVATE = "private-g01-operator-or-runner-marker"


class G01BindingConfigurationTests(unittest.TestCase):
    def test_example_and_exact_document_size_boundary(self):
        raw = _EXAMPLE.read_bytes()
        expected = BindingConfig(startup_timeout_seconds=45, request_timeout_seconds=180)
        self.assertEqual(parse_binding_config_v1(raw), expected)
        padded = raw + b"\n#" + b"x" * (MAXIMUM_DOCUMENT_BYTES - len(raw) - 2)
        self.assertEqual(len(padded), 8192)
        self.assertEqual(parse_binding_config_v1(padded), expected)
        for invalid in (b"", padded + b"x"):
            with self.subTest(size=len(invalid)), self.assertRaises(ValueError):
                parse_binding_config_v1(invalid)
        with self.assertRaises(TypeError):
            parse_binding_config_v1(raw.decode("utf-8"))

    def test_rejects_schema_shape_and_encoding_drift(self):
        raw = _EXAMPLE.read_bytes()
        for invalid in (
            b"\xff", b"not TOML",
            b"extra = 1\n" + raw,
            raw.replace(SCHEMA_ID.encode(), b"another.schema"),
            raw.replace(b"[runner]", b"[other]"),
            raw.replace(b"request_timeout_seconds", b"other_timeout"),
            raw + b"extra = 1\n",
            f'schema_id = "{SCHEMA_ID}"\nrunner = "not a table"\n'.encode(),
            raw.replace(b"request_timeout_seconds = 180", b"request_timeout_seconds = true"),
        ):
            with self.subTest(size=len(invalid)), self.assertRaises(ValueError):
                parse_binding_config_v1(invalid)

    def test_deadlines_reject_nonfinite_nonpositive_and_nonbuiltin_numbers(self):
        class NumericSubclass(float):
            pass

        for field in ("startup_timeout_seconds", "request_timeout_seconds"):
            for value in (True, False, 0, -1, float("nan"), float("inf"), -float("inf"), 10**1000, NumericSubclass(1), "1"):
                with self.subTest(field=field, type=type(value).__name__), self.assertRaises(ValueError):
                    BindingConfig(**{
                        "startup_timeout_seconds": 45,
                        "request_timeout_seconds": 180,
                        field: value,
                    })
        with self.assertRaises(ValueError):
            BindingConfig(startup_timeout_seconds=45.001, request_timeout_seconds=180)
        config = BindingConfig(startup_timeout_seconds=45, request_timeout_seconds=1)
        self.assertIs(type(config.startup_timeout_seconds), float)
        self.assertIs(type(config.request_timeout_seconds), float)


class G01BindingLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_construction_and_activation_acquire_no_live_resources(self):
        """Measure within one live event loop, before readiness can attach."""

        descriptors = set(os.listdir("/proc/self/fd"))
        threads = set(threading.enumerate())
        prepared = binding.prepare_binding(parse_binding_config_v1(_EXAMPLE.read_bytes()))
        owner = prepared.construct_owner()
        try:
            self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors)
            self.assertEqual(set(threading.enumerate()), threads)
            self.assertIs(prepared.activate_owner(owner), owner)
            self.assertEqual(set(os.listdir("/proc/self/fd")), descriptors)
            self.assertEqual(set(threading.enumerate()), threads)
            self.assertEqual(owner.analysis_kind_ref, "peaks_from_mol")
        finally:
            await owner.aclose()

    async def test_declared_preparation_wires_the_fixed_bounded_reader(self):
        """A patched read proves declaration wiring, not an installed-path read."""

        with patch("magnet_provider.analysis_implementation.read_bounded_regular_file", return_value=_EXAMPLE.read_bytes()) as read:
            prepared = binding.IMPLEMENTATION.prepare()
        read.assert_called_once_with(
            Path("/run/config/magnet-provider/implementations/g01.toml"),
            maximum_bytes=8192,
        )
        owner = prepared.construct_owner()
        try:
            self.assertIs(prepared.activate_owner(owner), owner)
        finally:
            await owner.aclose()

    async def test_declared_preparation_composes_the_native_reader_and_parser(self):
        """Redirect only final OS open; the installed operator mount is unproved."""

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "g01.toml"
            path.write_bytes(_EXAMPLE.read_bytes())
            native_open = os.open

            def open_fixture(requested_path, flags):
                self.assertEqual(requested_path, Path("/run/config/magnet-provider/implementations/g01.toml"))
                return native_open(path, flags)

            with patch("magnet_provider.local_input.os.open", side_effect=open_fixture) as opened:
                prepared = binding.IMPLEMENTATION.prepare()
            opened.assert_called_once()
        owner = prepared.construct_owner()
        try:
            self.assertIs(prepared.activate_owner(owner), owner)
        finally:
            await owner.aclose()


class G01BindingPublicationTests(unittest.TestCase):
    def test_installed_declaration_and_packaged_resources(self):
        implementation = binding.IMPLEMENTATION
        self.assertEqual(distribution("magnet-runner-contract-g01").version, "0.1.0")
        self.assertEqual(implementation.identity.implementation_ref, "g01")
        self.assertEqual(implementation.identity.analysis_kind_ref, "peaks_from_mol")
        self.assertEqual(implementation.runner_requirement.runner_ref, RUNNER_REF)
        self.assertEqual(implementation.runner_requirement.runner_contract_id, RUNNER_CONTRACT_ID)
        self.assertEqual(implementation.result_schema_id, "magnet.g01.prediction_observation.v1")
        self.assertEqual(implementation.maximum_result_bytes, MAX_CANONICAL_RESULT_BYTES)
        for path in (Path(binding.__file__), implementation.failure_policy_path, implementation.hello_description_path):
            self.assertTrue(path.is_file())
            self.assertTrue(path.resolve().is_relative_to(Path(sys.prefix).resolve()))

    def test_fixed_failures_render_without_reported_private_text(self):
        """Prepare real terminal bytes, not HTTP delivery or API acceptance."""

        policy = binding.IMPLEMENTATION.parse_failure_policy(binding.IMPLEMENTATION.failure_policy_path.read_bytes())
        expected_codes = {
            "provider_input_rejected": "input_rejected",
            "result_too_large": "result_too_large",
        }
        self.assertEqual({rule.kind for rule in policy.rules}, set(expected_codes) | {"model_input_rejected", "runner_execution_failed"})
        for kind, code in expected_codes.items():
            with self.subTest(kind=kind):
                publication = policy.resolve(ClassifiedAnalysisFailure(kind, ProviderDiagnosticText(_PRIVATE)))
                self.assertIs(type(publication), AnalysisFailed)
                command = prepare_attempt_fail(
                    execution_attempt_ref="execution_attempt:sha256:" + "a" * 64,
                    failure_code=publication.failure_code,
                    failure_message=publication.failure_message,
                )
                document = parse_canonical_json_bytes(command.canonical_body)
                self.assertEqual(document["failure_code"], code)
                self.assertEqual(document["failure_message"], publication.failure_message)
                self.assertNotIn(_PRIVATE.encode(), command.canonical_body)
                if kind == "provider_input_rejected":
                    message = document["failure_message"]
                    for fact in ("exactly smiles and solvent", "both strings", "same solvent", "1H", "13C", "separate jobs"):
                        self.assertIn(fact, message)
                    for obsolete in ("h_solvent", "c_solvent", "null"):
                        self.assertNotIn(obsolete, message)

    def test_model_and_worker_reasons_render_in_terminal_bytes(self):
        """Render admitted outer text; private causes are not provider inputs."""

        policy = binding.IMPLEMENTATION.parse_failure_policy(binding.IMPLEMENTATION.failure_policy_path.read_bytes())
        for kind, code, reason in (
            ("model_input_rejected", "input_rejected", "Cannot predict hydrogen: no eligible 1H atoms."),
            ("runner_execution_failed", "runner_execution_failed", "Cannot project G01 prediction result: numerical values must be finite."),
        ):
            with self.subTest(kind=kind):
                publication = policy.resolve(ClassifiedAnalysisFailure(kind, ProviderDiagnosticText(reason)))
                command = prepare_attempt_fail(
                    execution_attempt_ref="execution_attempt:sha256:" + "a" * 64,
                    failure_code=publication.failure_code, failure_message=publication.failure_message,
                )
                document = parse_canonical_json_bytes(command.canonical_body)
                self.assertEqual(document["failure_code"], code)
                self.assertEqual(document["failure_message"], reason)

    def test_policy_rejects_incomplete_local_and_malformed_publication_rules(self):
        raw = binding.IMPLEMENTATION.failure_policy_path.read_bytes()
        for invalid in (
            b"\xff", b"not TOML", b"failures = 1\n",
            raw.partition(b"[failures.result_too_large]")[0],
            raw + b'\n[failures.extra]\nfailure_code = "extra"\nfailure_message = "extra"\n',
            raw.replace(b"failure_code =", b"forward_reported_message = true\nfailure_code =", 1),
            raw.replace(b"failure_code =", b"submit_failure = false\nfailure_code =", 1),
            raw.replace(b"failure_message =", b"message =", 1),
            raw.replace(b"forward_failure_message = true", b"forward_failure_message = false"),
            raw.replace(b"failure_message =", b"forward_failure_message = true\nfailure_message =", 1),
            raw.replace(b'failure_code = "input_rejected"', b"failure_code = false", 1),
            raw.replace(b'failure_code = "input_rejected"', b'failure_code = ""', 1),
        ):
            with self.subTest(size=len(invalid)), self.assertRaises(ValueError):
                parse_analysis_failure_policy(invalid)
        with self.assertRaises(TypeError):
            parse_analysis_failure_policy(raw.decode("utf-8"))

    def test_startup_errors_render_only_closed_preparation_evidence(self):
        """Render the real wrapper: decoder context must not disclose its bytes."""

        raw = (_PRIVATE + ' = "unterminated').encode()
        for prepare, stage in (
            (binding._prepare_binding_document, "binding_config"),
            (binding.IMPLEMENTATION.parse_failure_policy, "failure_policy"),
        ):
            with self.subTest(stage=stage):
                try:
                    prepare(raw)
                except AnalysisImplementationPreparationError as error:
                    self.assertEqual((error.stage, error.reason), (stage, "invalid_configuration"))
                    self.assertNotIn(_PRIVATE, "".join(traceback.format_exception(error)))
                else:
                    self.fail("Malformed configuration did not block binding preparation.")

    def test_packaged_hello_renders_the_forward_offering_within_the_native_limit(self):
        description = binding.IMPLEMENTATION.hello_description_path.read_text(encoding="utf-8")
        self.assertLessEqual(len(description), MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS)
        offering = ProviderHelloAnalysisOffering(
            binding.IMPLEMENTATION.identity.analysis_kind_ref, description,
        )
        command = prepare_provider_hello(
            provider_ref="provider:g01-local-fixture", display_name="G01 local fixture",
            description="Local binding preparation check.", analysis_offerings=(offering,),
        )
        document = parse_canonical_json_bytes(command.canonical_body)
        self.assertEqual(document["analysis_offerings"], [{
            "analysis_kind_ref": "peaks_from_mol", "description": description,
        }])
        self.assertIn("not experimental measurements", description)
        self.assertIn("simulated spectra", description)


if __name__ == "__main__":
    unittest.main()
