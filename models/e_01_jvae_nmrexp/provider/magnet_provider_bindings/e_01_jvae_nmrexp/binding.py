"""Declare the complete provider-side E01 analysis implementation."""

from __future__ import annotations

from enum import Enum
from functools import partial
from typing import cast

from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.analysis_implementation_definition import (
    AnalysisImplementationPreparationError,
    AnalysisImplementationDefinition,
    PreparedAnalysisRuntime,
    RuntimePreparer,
)
from magnet_provider.controller import AnalysisFailurePolicy
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatEndpointSpec,
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    parse_e01_binding_config_v1,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import (
    E01BindingConfig as _E01BindingConfig,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.deployment_wiring import (
    E01DeploymentWiring,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    POLICY_PATH,
    parse_e01_analysis_failure_policy,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import IDENTITY
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    MAX_RESULT_BYTES,
    RESULT_SCHEMA_ID,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner import (
    E01Runtime,
)


class _PreparationStage(str, Enum):
    FAILURE_POLICY = "failure_policy"
    ENDPOINT_SPECS = "endpoint_specs"


def _construct_runtime() -> E01Runtime:
    return E01Runtime()


def _prepare_runtime(
    runtime: AnalysisRuntime,
    *,
    config: _E01BindingConfig,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
    wiring: E01DeploymentWiring,
) -> None:
    e01_runtime = cast(E01Runtime, runtime)
    e01_runtime.prepare(
        bind_interpreter_endpoints=partial(
            bind_openai_chat_endpoints,
            endpoint_specs,
            config.interpreter.call_policy,
        ),
        interpretation_timeout_seconds=(
            config.interpreter.interpretation_timeout_seconds
        ),
        runner_socket_path=str(wiring.provider_runner_socket_path),
        runner_startup_timeout_seconds=config.runner.startup_timeout_seconds,
        runner_request_timeout_seconds=config.runner.request_timeout_seconds,
    )


def prepare_e01_binding(
    config: _E01BindingConfig,
    wiring: E01DeploymentWiring,
) -> PreparedAnalysisRuntime:
    if wiring.capability_key != IDENTITY.implementation_ref:
        raise ValueError("wiring implementation must match the E01 identity")
    return _prepared_binding(config, wiring, _endpoint_specs(wiring))


def _prepared_binding(
    config: _E01BindingConfig,
    wiring: E01DeploymentWiring,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
) -> PreparedAnalysisRuntime:
    return PreparedAnalysisRuntime(
        construct_runtime=_construct_runtime,
        prepare_runtime=_runtime_preparer(config, wiring, endpoint_specs),
    )


def _runtime_preparer(
    config: _E01BindingConfig,
    wiring: E01DeploymentWiring,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
) -> RuntimePreparer:
    return partial(
        _prepare_runtime,
        config=config,
        endpoint_specs=endpoint_specs,
        wiring=wiring,
    )


def prepare_e01_binding_document(
    raw: bytes,
    *,
    wiring: E01DeploymentWiring,
) -> PreparedAnalysisRuntime:
    try:
        config = parse_e01_binding_config_v1(raw)
    except ValueError:
        raise AnalysisImplementationPreparationError(
            "binding_config",
            "invalid_configuration",
        ) from None
    return prepare_e01_binding(config, wiring)


def _endpoint_specs(
    wiring: E01DeploymentWiring,
) -> tuple[OpenAIChatEndpointSpec, ...]:
    # Local parsing failures may contain paths or configured endpoint material.
    # Export only the reviewed stage and reason codes to the generic process.
    try:
        return load_openai_chat_endpoint_specs(
            wiring.interpreter_config_container_path
        )
    except ValueError:
        raise AnalysisImplementationPreparationError(
            _PreparationStage.ENDPOINT_SPECS.value,
            "invalid_configuration",
        ) from None


def _parse_failure_policy(raw: bytes) -> AnalysisFailurePolicy:
    """Export reviewed evidence instead of parser-controlled text."""

    try:
        return parse_e01_analysis_failure_policy(raw)
    except ValueError:
        raise AnalysisImplementationPreparationError(
            _PreparationStage.FAILURE_POLICY.value,
            "invalid_configuration",
        ) from None


E01_DEFINITION = AnalysisImplementationDefinition(
    identity=IDENTITY,
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=_parse_failure_policy,
    terminal_state_slot="terminal-intent.v1.json",
)
