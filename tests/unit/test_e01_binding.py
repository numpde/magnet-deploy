from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.capability_definition import (
    AnalysisContract,
    CapabilityPreparationError,
    CapabilityDefinition,
    PreparedCapabilityBinding,
)
from magnet_provider.controller import AnalysisFailurePolicy, AnalysisFailureRule
from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider.startup_documents import CapabilityProcessConfig
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import E01_CAPABILITY


_BINDING_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.binding"
_RUNTIME_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner"


def _runtime_config() -> CapabilityProcessConfig:
    return CapabilityProcessConfig(
        runner_startup_timeout_seconds=45.0,
        runner_request_timeout_seconds=300.0,
        interpreter_request_timeout_seconds=30.0,
        interpreter_turn_timeout_seconds=90.0,
        interpretation_timeout_seconds=240.0,
    )


def _analysis_contract() -> AnalysisContract:
    return AnalysisContract(
        result_schema_id="magnet.e01.generation_observation.v1",
        maximum_result_bytes=786_432,
        failure_policy=AnalysisFailurePolicy(
            (AnalysisFailureRule("fixture_failure", None),)
        ),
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
            with patch(
                f"{_BINDING_MODULE}._prepare_endpoint_binding",
                return_value=((object(),), object()),
            ):
                prepared = E01_CAPABILITY.prepare_binding(
                    _runtime_config(), _analysis_contract()
                )
            build.assert_not_called()
            constructed = prepared.construct_runtime()

        self.assertIs(constructed, runtime)
        self.assertIs(type(prepared), PreparedCapabilityBinding)
        build.assert_called_once_with()

    def test_runtime_construction_acquires_no_child_resources(self) -> None:
        with patch(
            f"{_BINDING_MODULE}._prepare_endpoint_binding",
            return_value=((object(),), object()),
        ):
            prepared = E01_CAPABILITY.prepare_binding(
                _runtime_config(), _analysis_contract()
            )
        with patch(f"{_RUNTIME_MODULE}.httpx.AsyncClient") as http, patch(
            f"{_RUNTIME_MODULE}.E01RunnerBootOwner"
        ) as runner, patch(f"{_RUNTIME_MODULE}.E01AnalysisProcessor") as processor:
            prepared.construct_runtime()

        http.assert_not_called()
        runner.assert_not_called()
        processor.assert_not_called()

    def test_prepares_runtime_with_e01_resource_facts(self) -> None:
        runtime = Mock()
        config = _runtime_config()
        specs = (object(),)
        policy = object()
        with patch(
            f"{_BINDING_MODULE}._prepare_endpoint_binding",
            return_value=(specs, policy),
        ):
            prepared_binding = E01_CAPABILITY.prepare_binding(
                config, _analysis_contract()
            )
            prepared_binding.prepare_runtime(runtime)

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

    def test_untyped_preparation_failure_remains_fatal(self) -> None:
        failure = ValueError("unexpected binding defect")
        with patch(
            f"{_BINDING_MODULE}._prepare_endpoint_binding",
            side_effect=failure,
        ), patch(f"{_BINDING_MODULE}.E01Runtime") as construct:
            with self.assertRaises(ValueError) as raised:
                E01_CAPABILITY.prepare_binding(_runtime_config(), _analysis_contract())

        self.assertIs(raised.exception, failure)
        construct.assert_not_called()

    def test_endpoint_call_policy_failure_is_bounded(self) -> None:
        private = "/private/path?api_key=secret\nforged"
        with patch(
            f"{_BINDING_MODULE}.OpenAIChatCallPolicy",
            side_effect=ValueError(private),
        ), self.assertRaises(CapabilityPreparationError) as raised:
            e01_binding._prepare_endpoint_binding(_runtime_config())

        self.assertEqual(raised.exception.stage, "endpoint_call_policy")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn(private, str(raised.exception))

    def test_endpoint_spec_failure_is_bounded(self) -> None:
        private = "/private/path?api_key=secret\nforged"
        with patch(
            f"{_BINDING_MODULE}.load_openai_chat_endpoint_specs",
            side_effect=ValueError(private),
        ), self.assertRaises(CapabilityPreparationError) as raised:
            e01_binding._prepare_endpoint_binding(_runtime_config())

        self.assertEqual(raised.exception.stage, "endpoint_specs")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn(private, str(raised.exception))

    def test_rejects_invalid_runtime_policy_before_endpoint_reads(self) -> None:
        invalid = (
            ("interpretation_timeout_seconds", 0),
            ("runner_startup_timeout_seconds", 46),
            ("runner_request_timeout_seconds", float("inf")),
        )
        with patch(f"{_BINDING_MODULE}._prepare_endpoint_binding") as prepare:
            for field, value in invalid:
                with self.subTest(field=field), self.assertRaises(
                    CapabilityPreparationError
                ) as raised:
                    E01_CAPABILITY.prepare_binding(
                        replace(_runtime_config(), **{field: value}),
                        _analysis_contract(),
                    )
                self.assertEqual(raised.exception.stage, "runtime_policy")
                self.assertEqual(raised.exception.reason, "invalid_configuration")

        prepare.assert_not_called()

    def test_runtime_binds_only_the_prepared_endpoint_snapshot(self) -> None:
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
            prepared_binding = E01_CAPABILITY.prepare_binding(
                config, _analysis_contract()
            )
            prepared_binding.prepare_runtime(runtime)
            callback = runtime.prepare.call_args.kwargs["bind_interpreter_endpoints"]
            self.assertIs(callback(http_client=interpreter_http), endpoints)

        prepare.assert_called_once_with(config)
        bind.assert_called_once_with(specs, policy, http_client=interpreter_http)


if __name__ == "__main__":
    unittest.main()
