from __future__ import annotations

from datetime import UTC, datetime
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.startup_documents import CapabilityProcessConfig
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY


_BINDING_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.binding"


def _runtime_config() -> CapabilityProcessConfig:
    return CapabilityProcessConfig(
        generation_id="fixture-generation",
        not_before=datetime(2026, 7, 17, tzinfo=UTC),
        not_after=None,
        runner_startup_timeout_seconds=45.0,
        runner_request_timeout_seconds=300.0,
        interpreter_request_timeout_seconds=30.0,
        interpreter_turn_timeout_seconds=90.0,
        interpretation_timeout_seconds=240.0,
        analysis_unavailable_initial_retry_interval_seconds=5.0,
        analysis_unavailable_maximum_retry_interval_seconds=60.0,
    )


class E01CapabilityDefinitionTests(unittest.TestCase):
    def test_exports_one_exact_static_definition(self) -> None:
        self.assertIs(type(E01_CAPABILITY), CapabilityDefinition)
        self.assertEqual(
            E01_CAPABILITY.identity,
            CapabilityIdentity(
                "e01",
                "mol_from_1h_peaks",
                "e_01_jvae_nmrexp",
                "magnet.e01.runner.v1",
            ),
        )
        self.assertEqual(
            E01_CAPABILITY.result_schema_id,
            "magnet.e01.generation_observation.v1",
        )

    def test_retains_policy_result_and_legacy_state_facts(self) -> None:
        self.assertEqual(E01_CAPABILITY.maximum_result_bytes, 786_432)
        self.assertEqual(
            E01_CAPABILITY.failure_policy_path.name,
            "analysis_failure_policy.toml",
        )
        self.assertEqual(
            E01_CAPABILITY.terminal_state_slot,
            "terminal-intent.v1.json",
        )

    def test_constructs_runtime_only_when_invoked(self) -> None:
        runtime = object()
        with patch(f"{_BINDING_MODULE}.E01Runtime", return_value=runtime) as build:
            constructed = E01_CAPABILITY.construct_runtime()

        self.assertIs(constructed, runtime)
        build.assert_called_once_with()

    def test_prepares_runtime_with_e01_resource_facts(self) -> None:
        runtime = Mock()
        config = _runtime_config()
        E01_CAPABILITY.prepare_runtime(runtime, config)

        prepared = runtime.prepare.call_args.kwargs
        self.assertEqual(prepared["runner_socket_path"], "/run/magnet/runner.sock")
        self.assertEqual(prepared["interpretation_timeout_seconds"], 240.0)
        self.assertEqual(prepared["runner_startup_timeout_seconds"], 45.0)
        self.assertEqual(prepared["runner_request_timeout_seconds"], 300.0)

    def test_runtime_and_startup_share_the_endpoint_loader(self) -> None:
        config = _runtime_config()
        interpreter_http = Mock()
        endpoints = object()
        runtime = Mock()
        with patch(f"{_BINDING_MODULE}._load_endpoints", return_value=endpoints) as load:
            E01_CAPABILITY.prepare_runtime(runtime, config)
            callback = runtime.prepare.call_args.kwargs["load_interpreter_endpoints"]
            self.assertIs(callback(interpreter_http=interpreter_http), endpoints)
            E01_CAPABILITY.validate_startup(
                config, interpreter_http=interpreter_http
            )

        self.assertEqual(load.call_count, 2)
        load.assert_called_with(config, interpreter_http=interpreter_http)


if __name__ == "__main__":
    unittest.main()
