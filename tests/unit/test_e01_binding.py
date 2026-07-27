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
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_CAPABILITY,
    prepare_e01_binding,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import (
    E01BindingConfig,
    E01InterpreterPolicy,
    E01RunnerPolicy,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.deployment_wiring import (
    E01DeploymentWiring,
)


_BINDING_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.binding"
_RUNTIME_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner"
_WIRING = E01DeploymentWiring(
    capability_key="e01",
    binding_config_container_path=Path("/fixture/e01.toml"),
    interpreter_config_container_path=Path("/fixture/endpoints"),
    provider_session_directory=Path("/fixture/provider-session"),
    runner_session_directory=Path("/fixture/runner-session"),
    runner_socket_name="runner.sock",
    runner_service_name="fixture-runner",
    session_volume_name="fixture-runner-session",
)


def _analysis_contract() -> AnalysisContract:
    return AnalysisContract(
        result_schema_id="magnet.e01.generation_observation.v1",
        maximum_result_bytes=786_432,
        failure_policy=AnalysisFailurePolicy(
            (AnalysisFailureRule("fixture_failure", None),)
        ),
    )


def _e01_config() -> E01BindingConfig:
    return E01BindingConfig(
        runner=E01RunnerPolicy(
            startup_timeout_seconds=45,
            request_timeout_seconds=300,
        ),
        interpreter=E01InterpreterPolicy(
            call_policy=OpenAIChatCallPolicy(
                request_timeout_seconds=30,
                turn_timeout_seconds=90,
            ),
            interpretation_timeout_seconds=240,
        ),
    )


class E01BindingConfigTests(unittest.TestCase):
    def test_retains_normalized_runner_and_interpreter_policy(self) -> None:
        config = _e01_config()

        self.assertEqual(config.runner.startup_timeout_seconds, 45.0)
        self.assertEqual(config.runner.request_timeout_seconds, 300.0)
        self.assertEqual(config.interpreter.interpretation_timeout_seconds, 240.0)

    def test_rejects_invalid_runner_policy(self) -> None:
        for startup, request in ((True, 300), (0, 300), (46, 300), (45, 10**1000)):
            with self.subTest(startup=startup, request=request):
                with self.assertRaises(ValueError):
                    E01RunnerPolicy(
                        startup_timeout_seconds=startup,
                        request_timeout_seconds=request,
                    )

    def test_rejects_invalid_interpreter_policy(self) -> None:
        with self.assertRaises(TypeError):
            E01InterpreterPolicy(  # type: ignore[arg-type]
                call_policy=object(), interpretation_timeout_seconds=240
            )
        with self.assertRaises(ValueError):
            E01InterpreterPolicy(
                call_policy=OpenAIChatCallPolicy(
                    request_timeout_seconds=30,
                    turn_timeout_seconds=90,
                ),
                interpretation_timeout_seconds=float("inf"),
            )

    def test_requires_exact_nested_policy_values(self) -> None:
        for runner, interpreter in (
            (object(), _e01_config().interpreter),
            (_e01_config().runner, object()),
        ):
            with self.assertRaises(TypeError):
                E01BindingConfig(  # type: ignore[arg-type]
                    runner=runner, interpreter=interpreter
                )


class E01CapabilityDefinitionTests(unittest.TestCase):
    def test_rejects_foreign_deployment_wiring(self) -> None:
        contract = _analysis_contract()
        invalid = object()
        with self.assertRaises(TypeError):
            prepare_e01_binding(
                _e01_config(), contract, invalid  # type: ignore[arg-type]
            )
        foreign = replace(_WIRING, capability_key="other")
        with self.assertRaises(ValueError):
            prepare_e01_binding(_e01_config(), contract, foreign)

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
                f"{_BINDING_MODULE}._endpoint_specs",
                return_value=(object(),),
            ):
                prepared = prepare_e01_binding(
                    _e01_config(), _analysis_contract(), _WIRING
                )
            build.assert_not_called()
            constructed = prepared.construct_runtime()

        self.assertIs(constructed, runtime)
        self.assertIs(type(prepared), PreparedCapabilityBinding)
        build.assert_called_once_with()

    def test_runtime_construction_acquires_no_child_resources(self) -> None:
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=(object(),),
        ):
            prepared = prepare_e01_binding(
                _e01_config(), _analysis_contract(), _WIRING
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
        config = _e01_config()
        specs = (object(),)
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=specs,
        ):
            prepared_binding = prepare_e01_binding(
                config, _analysis_contract(), _WIRING
            )
            prepared_binding.prepare_runtime(runtime)

        prepared = runtime.prepare.call_args.kwargs
        self.assertEqual(
            prepared["runner_socket_path"],
            "/fixture/provider-session/runner.sock",
        )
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
            prepared_specs = e01_binding._endpoint_specs(_WIRING)

        self.assertIs(prepared_specs, specs)
        load.assert_called_once_with(
            Path("/fixture/endpoints")
        )

    def test_untyped_preparation_failure_remains_fatal(self) -> None:
        failure = ValueError("unexpected binding defect")
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            side_effect=failure,
        ), patch(f"{_BINDING_MODULE}.E01Runtime") as construct:
            with self.assertRaises(ValueError) as raised:
                prepare_e01_binding(
                    _e01_config(), _analysis_contract(), _WIRING
                )

        self.assertIs(raised.exception, failure)
        construct.assert_not_called()

    def test_endpoint_spec_failure_is_bounded(self) -> None:
        private = "/private/path?api_key=secret\nforged"
        with patch(
            f"{_BINDING_MODULE}.load_openai_chat_endpoint_specs",
            side_effect=ValueError(private),
        ), self.assertRaises(CapabilityPreparationError) as raised:
            e01_binding._endpoint_specs(_WIRING)

        self.assertEqual(raised.exception.stage, "endpoint_specs")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn(private, str(raised.exception))

    def test_runtime_binds_only_the_prepared_endpoint_snapshot(self) -> None:
        config = _e01_config()
        interpreter_http = Mock()
        endpoints = object()
        runtime = Mock()
        specs = (object(),)
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=specs,
        ) as prepare, patch(
            f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
            autospec=True,
            return_value=endpoints,
        ) as bind:
            prepared_binding = prepare_e01_binding(
                config, _analysis_contract(), _WIRING
            )
            prepared_binding.prepare_runtime(runtime)
            callback = runtime.prepare.call_args.kwargs["bind_interpreter_endpoints"]
            self.assertIs(callback(http_client=interpreter_http), endpoints)

        prepare.assert_called_once_with(_WIRING)
        call_policy = config.interpreter.call_policy
        bind.assert_called_once_with(
            specs, call_policy, http_client=interpreter_http
        )


if __name__ == "__main__":
    unittest.main()
