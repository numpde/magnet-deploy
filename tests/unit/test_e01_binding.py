from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch, sentinel

from magnet_provider.analysis_implementation import AnalysisImplementationPreparationError
from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_IMPLEMENTATION,
    prepare_e01_binding,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import (
    E01BindingConfig,
    E01InterpreterPolicy,
    E01RunnerPolicy,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    MAXIMUM_DOCUMENT_BYTES,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01AnalysisProcessor,
    REPORT_INPUT_PROBLEM_DESCRIPTION,
    SUBMIT_INTERPRETATION_DESCRIPTION,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA,
)


_BINDING_MODULE = "magnet_provider_bindings.e_01_jvae_nmrexp.binding"
_RUNTIME_MODULE = "magnet_provider.openai_chat_generation_runtime"
_BOOT_OWNER_MODULE = "magnet_provider.single_runner_boot_owner"
_E01_CONFIG = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/provider/e01.toml.example"
).read_bytes()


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
        with self.assertRaises(ValueError):
            E01InterpreterPolicy(
                call_policy=OpenAIChatCallPolicy(
                    request_timeout_seconds=30,
                    turn_timeout_seconds=90,
                ),
                interpretation_timeout_seconds=float("inf"),
            )


class E01BindingTests(unittest.IsolatedAsyncioTestCase):
    def test_submit_interpretation_schema_exposes_the_e01_shape(self) -> None:
        schema = SUBMIT_INTERPRETATION_VALUE_SCHEMA
        self.assertCountEqual(schema["required"], ["atom_counts", "nmr"])
        self.assertIs(schema["additionalProperties"], False)
        properties = schema["properties"]
        self.assertNotIn("smiles", properties)
        self.assertEqual(properties["atom_counts"]["minProperties"], 1)
        self.assertEqual(
            properties["atom_counts"]["additionalProperties"],
            {"type": "integer", "minimum": 1},
        )
        nmr = properties["nmr"]
        self.assertCountEqual(nmr["required"], ["solvent", "mhz", "peaks"])
        self.assertIs(nmr["additionalProperties"], False)
        mhz = nmr["properties"]["mhz"]
        self.assertEqual(mhz["type"], ["number", "null"])
        self.assertEqual(mhz["exclusiveMinimum"], 0)
        self.assertIn("stated in the source", mhz["description"])
        solvent = nmr["properties"]["solvent"]
        self.assertEqual(solvent["type"], ["string", "null"])
        self.assertIn(None, solvent["enum"])
        self.assertNotIn("not_known", solvent["enum"])
        self.assertIn("stated in the source", solvent["description"])
        peaks = nmr["properties"]["peaks"]
        self.assertEqual(peaks["minItems"], 1)
        self.assertCountEqual(
            peaks["items"]["required"],
            ["shift_lo", "shift_hi", "integral", "j_vals", "multiplicity"],
        )
        self.assertIs(peaks["items"]["additionalProperties"], False)
        self.assertCountEqual(
            peaks["items"]["properties"]["multiplicity"]["type"],
            ["string", "null"],
        )

    def test_implementation_reads_and_prepares_its_e01_document(self) -> None:
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=_E01_CONFIG,
        ) as read, patch.object(
            e01_binding, "_endpoint_specs", return_value=(sentinel.endpoint,)
        ):
            E01_IMPLEMENTATION.prepare()

        read.assert_called_once_with(
            Path("/run/config/magnet-provider/implementations/e01.toml"),
            maximum_bytes=MAXIMUM_DOCUMENT_BYTES,
        )

    def test_implementation_redacts_invalid_e01_document(self) -> None:
        private = b'private_path = "/secret/config.toml"'
        with patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=private,
        ):
            with self.assertRaises(AnalysisImplementationPreparationError) as raised:
                E01_IMPLEMENTATION.prepare()

        self.assertEqual(raised.exception.stage, "binding_config")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn("secret", str(raised.exception))

    def test_constructs_runtime_only_when_invoked(self) -> None:
        runtime = object()
        with patch(
            f"{_BINDING_MODULE}.OpenAIChatGenerationRuntime",
            return_value=runtime,
        ) as build:
            with patch(
                f"{_BINDING_MODULE}._endpoint_specs",
                return_value=(object(),),
            ):
                prepared = prepare_e01_binding(_e01_config())
            build.assert_not_called()
            constructed = prepared.construct_owner()

        self.assertIs(constructed, runtime)
        build.assert_called_once_with()

    def test_runtime_construction_acquires_no_child_resources(self) -> None:
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=(object(),),
        ):
            prepared = prepare_e01_binding(_e01_config())
        with patch(f"{_RUNTIME_MODULE}.httpx.AsyncClient") as http, patch(
            f"{_BINDING_MODULE}.E01UnixRunnerBackend"
        ) as backend, patch(
            f"{_BOOT_OWNER_MODULE}.ThreadPoolExecutor"
        ) as executor, patch(
            f"{_BINDING_MODULE}.E01AnalysisProcessor"
        ) as processor:
            prepared.construct_owner()

        http.assert_not_called()
        backend.assert_not_called()
        executor.assert_not_called()
        processor.assert_not_called()

    async def test_activates_owner_with_e01_resource_facts(self) -> None:
        config = _e01_config()
        specs = (object(),)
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
            f"{_BINDING_MODULE}.E01UnixRunnerBackend",
            return_value=backend,
        ) as open_backend:
            prepared_binding = prepare_e01_binding(config)
            open_backend.assert_not_called()
            runtime = prepared_binding.construct_owner()
            open_backend.assert_not_called()
            with patch(
                f"{_RUNTIME_MODULE}.httpx.AsyncClient",
                return_value=http,
            ), patch(
                f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
                return_value=endpoints,
            ) as bind_endpoints:
                processor = prepared_binding.activate_owner(runtime)

        self.assertIs(type(processor), E01AnalysisProcessor)
        open_backend.assert_called_once_with(
            socket_path="/run/magnet/implementations/e01/runner.sock",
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
        config = _e01_config()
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
            f"{_BINDING_MODULE}.E01UnixRunnerBackend",
            return_value=backend,
        ), patch(
            f"{_RUNTIME_MODULE}.httpx.AsyncClient",
            return_value=http,
        ), patch(
            f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
            return_value=endpoints,
        ), patch(
            f"{_BINDING_MODULE}.E01AnalysisProcessor",
            side_effect=ValueError("processor invalid"),
        ):
            prepared = prepare_e01_binding(config)
            runtime = prepared.construct_owner()
            with self.assertRaisesRegex(ValueError, "processor invalid"):
                prepared.activate_owner(runtime)

        await runtime.aclose()
        endpoints.join_response_releases.assert_awaited_once_with()
        http.aclose.assert_awaited_once_with()
        backend.aclose.assert_awaited_once_with()

    def test_untyped_preparation_failure_remains_fatal(self) -> None:
        failure = ValueError("unexpected binding defect")
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            side_effect=failure,
        ), patch(
            f"{_BINDING_MODULE}.OpenAIChatGenerationRuntime"
        ) as construct:
            with self.assertRaises(ValueError) as raised:
                prepare_e01_binding(_e01_config())

        self.assertIs(raised.exception, failure)
        construct.assert_not_called()

    def test_endpoint_spec_failure_is_bounded(self) -> None:
        private = "/private/path?api_key=secret\nforged"
        with patch(
            f"{_BINDING_MODULE}.load_openai_chat_endpoint_specs",
            side_effect=ValueError(private),
        ), self.assertRaises(AnalysisImplementationPreparationError) as raised:
            e01_binding._endpoint_specs()

        self.assertEqual(raised.exception.stage, "endpoint_specs")
        self.assertEqual(raised.exception.reason, "invalid_configuration")
        self.assertNotIn(private, str(raised.exception))

    def test_runtime_binds_only_the_prepared_endpoint_snapshot(self) -> None:
        config = _e01_config()
        interpreter_http = Mock()
        endpoints = object()
        generation_backend = Mock()
        runtime = Mock(
            acquire=Mock(
                return_value=(
                    Mock(endpoints=(sentinel.endpoint,)),
                    generation_backend,
                )
            )
        )
        specs = (object(),)
        with patch(
            f"{_BINDING_MODULE}._endpoint_specs",
            return_value=specs,
        ) as prepare, patch(
            f"{_BINDING_MODULE}.bind_openai_chat_endpoints",
            autospec=True,
            return_value=endpoints,
        ) as bind:
            prepared_binding = prepare_e01_binding(config)
            prepared_binding.activate_owner(runtime)
            callback = runtime.acquire.call_args.kwargs[
                "bind_interpreter_endpoints"
            ]
            self.assertIs(callback(http_client=interpreter_http), endpoints)

        prepare.assert_called_once_with()
        call_policy = config.interpreter.call_policy
        bind.assert_called_once_with(
            specs,
            call_policy,
            http_client=interpreter_http,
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


if __name__ == "__main__":
    unittest.main()
