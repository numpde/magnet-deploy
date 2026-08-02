"""Prove the installed embedded fixture's complete static authority."""

from importlib.metadata import distribution
from pathlib import Path
import unittest
from unittest.mock import patch

from magnet_provider.analysis_implementation import (
    AnalysisImplementationPreparationError,
)
from magnet_provider.controller import ClassifiedAnalysisFailure
from magnet_provider_bindings.embedded_fixture.binding import (
    EMBEDDED_FIXTURE_IMPLEMENTATION,
    prepare_embedded_fixture_binding,
)
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
    MAXIMUM_DOCUMENT_BYTES,
)
from magnet_provider_bindings.embedded_fixture.runtime_owner import (
    EmbeddedFixtureRuntime,
)


_EXAMPLE = Path(
    "/reviewed-root/models/embedded_fixture/provider/"
    "embedded_fixture.toml.example"
)


class EmbeddedFixtureBindingTests(unittest.TestCase):
    def test_installed_distribution_exports_one_complete_runnerless_authority(
        self,
    ) -> None:
        self.assertEqual(
            distribution("magnet-provider-binding-embedded-fixture").version,
            "0.1.0",
        )
        implementation = EMBEDDED_FIXTURE_IMPLEMENTATION
        self.assertEqual(
            (
                implementation.identity.implementation_ref,
                implementation.identity.analysis_kind_ref,
                implementation.result_schema_id,
                implementation.maximum_result_bytes,
                implementation.terminal_state_slot,
            ),
            (
                "embedded_fixture",
                "embedded_fixture_analysis",
                "magnet.embedded_fixture.result.v1",
                1024,
                "terminal-intent.embedded-fixture.v1.json",
            ),
        )
        self.assertIsNone(implementation.runner_requirement)
        self.assertTrue(implementation.failure_policy_path.is_file())
        self.assertTrue(implementation.hello_description_path.is_file())

    def test_direct_preparation_is_resource_free(self) -> None:
        prepared = prepare_embedded_fixture_binding(
            EmbeddedFixtureBindingConfig("direct result")
        )

        owner = prepared.construct_owner()

        self.assertIs(type(owner), EmbeddedFixtureRuntime)
        self.assertFalse(hasattr(owner, "processor"))

    def test_static_preparation_reads_the_fixed_bounded_document(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=_EXAMPLE.read_bytes(),
        ) as read:
            prepared = EMBEDDED_FIXTURE_IMPLEMENTATION.prepare()

        self.assertEqual(
            read.call_args.args[0],
            Path(
                "/run/config/magnet-provider/implementations/"
                "embedded_fixture.toml"
            ),
        )
        self.assertEqual(
            read.call_args.kwargs["maximum_bytes"], MAXIMUM_DOCUMENT_BYTES
        )
        self.assertIs(type(prepared.construct_owner()), EmbeddedFixtureRuntime)

    def test_binding_and_failure_policy_errors_are_closed(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=b"invalid",
        ), self.assertRaises(AnalysisImplementationPreparationError) as binding:
            EMBEDDED_FIXTURE_IMPLEMENTATION.prepare()
        self.assertEqual(
            (binding.exception.stage, binding.exception.reason),
            ("binding_config", "invalid_configuration"),
        )

        policy = EMBEDDED_FIXTURE_IMPLEMENTATION.parse_failure_policy(
            EMBEDDED_FIXTURE_IMPLEMENTATION.failure_policy_path.read_bytes()
        )
        failure = policy.resolve(ClassifiedAnalysisFailure("blank_input"))
        self.assertEqual(
            (failure.failure_code, failure.failure_message),
            (
                "input_rejected",
                "The submitted analysis input must contain non-whitespace text.",
            ),
        )
        with self.assertRaises(AnalysisImplementationPreparationError) as invalid:
            EMBEDDED_FIXTURE_IMPLEMENTATION.parse_failure_policy(b"invalid")
        self.assertEqual(
            (invalid.exception.stage, invalid.exception.reason),
            ("failure_policy", "invalid_configuration"),
        )


if __name__ == "__main__":
    unittest.main()
