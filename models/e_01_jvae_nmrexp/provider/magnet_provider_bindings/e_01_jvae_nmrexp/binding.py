"""Declare the complete provider-side E01 capability composition."""

from __future__ import annotations

from enum import Enum
from functools import partial
from typing import cast

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.capability_definition import (
    AnalysisContract,
    CapabilityPreparationError,
    CapabilityDefinition,
    PreparedCapabilityBinding,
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
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01_ANALYSIS_KIND_REF,
    MAX_RESULT_BYTES,
    RESULT_SCHEMA_ID,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runner_session import (
    RUNNER_CONTRACT_ID,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.runtime_owner import (
    E01Runtime,
    RUNNER_REF,
)


_IDENTITY = CapabilityIdentity(
    key="e01",
    analysis_kind_ref=E01_ANALYSIS_KIND_REF,
    runner_ref=RUNNER_REF,
    runner_contract_id=RUNNER_CONTRACT_ID,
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
    analysis_contract: AnalysisContract,
    wiring: E01DeploymentWiring,
) -> PreparedCapabilityBinding:
    _require_binding_inputs(config, wiring)
    return _prepared_binding(
        config, analysis_contract, wiring, _endpoint_specs(wiring)
    )


def _require_binding_inputs(
    config: object, wiring: object
) -> None:
    if type(config) is not _E01BindingConfig:
        raise TypeError("config must be an exact E01BindingConfig")
    if type(wiring) is not E01DeploymentWiring:
        raise TypeError("wiring must be an exact E01DeploymentWiring")
    if wiring.capability_key != _IDENTITY.key:
        raise ValueError("wiring capability must match the E01 identity")


def _prepared_binding(
    config: _E01BindingConfig,
    analysis_contract: AnalysisContract,
    wiring: E01DeploymentWiring,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
) -> PreparedCapabilityBinding:
    return PreparedCapabilityBinding(
        identity=_IDENTITY,
        analysis_contract=analysis_contract,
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
    analysis_contract: AnalysisContract,
    *,
    wiring: E01DeploymentWiring,
) -> PreparedCapabilityBinding:
    try:
        config = parse_e01_binding_config_v1(raw)
    except ValueError:
        raise CapabilityPreparationError(
            "binding_config",
            "invalid_configuration",
        ) from None
    return prepare_e01_binding(config, analysis_contract, wiring)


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
        raise CapabilityPreparationError(
            _PreparationStage.ENDPOINT_SPECS.value,
            "invalid_configuration",
        ) from None


def _parse_failure_policy(raw: bytes) -> AnalysisFailurePolicy:
    """Export reviewed evidence instead of parser-controlled text."""

    try:
        return parse_e01_analysis_failure_policy(raw)
    except ValueError:
        raise CapabilityPreparationError(
            _PreparationStage.FAILURE_POLICY.value,
            "invalid_configuration",
        ) from None


E01_CAPABILITY = CapabilityDefinition(
    identity=_IDENTITY,
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=_parse_failure_policy,
    terminal_state_slot="terminal-intent.v1.json",
)
