from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider.startup_documents import CapabilityProcessConfig
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY


_BINDING_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.binding"


def _runtime_config() -> CapabilityProcessConfig:
    return CapabilityProcessConfig(
        runner_startup_timeout_seconds=45.0,
        runner_request_timeout_seconds=300.0,
        interpreter_request_timeout_seconds=30.0,
        interpreter_turn_timeout_seconds=90.0,
        interpretation_timeout_seconds=240.0,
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
        specs = (object(),)
        policy = object()
        with patch(
            f"{_BINDING_MODULE}._prepare_endpoint_binding",
            return_value=(specs, policy),
        ):
            E01_CAPABILITY.prepare_runtime(runtime, config)

        prepared = runtime.prepare.call_args.kwargs
        self.assertEqual(prepared["runner_socket_path"], "/run/magnet/runner.sock")
        self.assertEqual(prepared["interpretation_timeout_seconds"], 240.0)
        self.assertEqual(prepared["runner_startup_timeout_seconds"], 45.0)
        self.assertEqual(prepared["runner_request_timeout_seconds"], 300.0)
        self.assertIn("bind_interpreter_endpoints", prepared)

    def test_prepares_the_fixed_endpoint_snapshot(self) -> None:
        specs = (object(),)
        with patch(
            f"{_BINDING_MODULE}.load_openai_chat_endpoint_specs",
            return_value=specs,
        ) as load:
            prepared_specs, _policy = e01_binding._prepare_endpoint_binding(
                _runtime_config()
            )

        self.assertIs(prepared_specs, specs)
        load.assert_called_once_with(
            Path("/run/secrets/magnet-provider/openai-chat-completions.d")
        )

    def test_prepares_the_call_policy_from_e01_config(self) -> None:
        with patch(
            f"{_BINDING_MODULE}.load_openai_chat_endpoint_specs",
            return_value=(object(),),
        ):
            _specs, policy = e01_binding._prepare_endpoint_binding(_runtime_config())

        self.assertIs(type(policy), OpenAIChatCallPolicy)
        self.assertEqual(policy.request_timeout_seconds, 30.0)
        self.assertEqual(policy.turn_timeout_seconds, 90.0)

    def test_endpoint_preparation_failure_precedes_runtime_preparation(self) -> None:
        runtime = Mock()
        with patch(
            f"{_BINDING_MODULE}._prepare_endpoint_binding",
            side_effect=ValueError("invalid endpoint configuration"),
        ), self.assertRaisesRegex(ValueError, "invalid endpoint configuration"):
            E01_CAPABILITY.prepare_runtime(runtime, _runtime_config())

        runtime.prepare.assert_not_called()

    def test_runtime_and_startup_share_prepared_endpoint_facts(self) -> None:
        config = _runtime_config()
        interpreter_http = Mock()
        endpoints = object()
        runtime = Mock()
        specs = (object(),)
        policy = object()
        with patch(
            f"{_BINDING_MODULE}._prepare_endpoint_binding",
            return_value=(specs, policy),
        ) as prepare, patch(
            f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
            autospec=True,
            return_value=endpoints,
        ) as bind:
            E01_CAPABILITY.prepare_runtime(runtime, config)
            callback = runtime.prepare.call_args.kwargs["bind_interpreter_endpoints"]
            self.assertIs(callback(http_client=interpreter_http), endpoints)
            E01_CAPABILITY.validate_startup(
                config, interpreter_http=interpreter_http
            )

        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(bind.call_count, 2)
        bind.assert_called_with(specs, policy, http_client=interpreter_http)


if __name__ == "__main__":
    unittest.main()
