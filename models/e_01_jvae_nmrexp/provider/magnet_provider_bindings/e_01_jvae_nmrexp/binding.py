"""Declare the complete provider-side E01 analysis implementation."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import cast

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    ProviderAnalysisProcessor,
)
from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    AnalysisImplementationPreparationError,
    RunnerContractRequirement,
    prepare_document_analysis_implementation,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
)
from magnet_provider.local_input import LocalDocumentSpec
from magnet_provider.openai_chat_generation_runtime import (
    OpenAIChatGenerationRuntime,
)
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatCallPolicy,
    OpenAIChatEndpointSpec,
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import (
    MAXIMUM_DOCUMENT_BYTES,
    parse_e01_binding_config_v2,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_policy import (
    E01BindingConfig as _E01BindingConfig,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.analysis_failure_policy import (
    POLICY_PATH,
    parse_e01_analysis_failure_policy,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import (
    ANALYSIS_KIND_REF,
    IMPLEMENTATION_REF,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    E01AnalysisProcessor,
    MAX_RESULT_BYTES,
    REPORT_INPUT_PROBLEM_DESCRIPTION,
    RESULT_SCHEMA_ID,
    SUBMIT_INTERPRETATION_DESCRIPTION,
    SUBMIT_INTERPRETATION_VALUE_SCHEMA,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.unix_runner_backend import (
    E01UnixRunnerBackend,
)
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.identity import (
    RUNNER_CONTRACT_ID,
    RUNNER_REF,
    RUNNER_SOCKET_NAME,
)


_E01_BINDING_DOCUMENT = LocalDocumentSpec(
    Path(f"/run/config/magnet-provider/implementations/{IMPLEMENTATION_REF}.toml"),
    MAXIMUM_DOCUMENT_BYTES,
)
_INTERPRETER_CONFIG_PATH = Path(
    f"/run/secrets/magnet-provider/implementations/{IMPLEMENTATION_REF}/"
    "openai-chat-completions.d"
)
_RUNNER_SOCKET_PATH = (
    Path("/run/magnet/implementations") / IMPLEMENTATION_REF / RUNNER_SOCKET_NAME
)


def _activate_owner(
    owner: AnalysisRuntimeOwner,
    *,
    config: _E01BindingConfig,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
) -> ProviderAnalysisProcessor:
    runtime = cast(OpenAIChatGenerationRuntime, owner)
    endpoints, generation_backend = runtime.acquire(
        bind_interpreter_endpoints=partial(
            bind_openai_chat_endpoints,
            endpoint_specs,
            config.interpreter.call_policy,
            submit_interpretation_description=(
                SUBMIT_INTERPRETATION_DESCRIPTION
            ),
            submit_interpretation_value_schema=(
                SUBMIT_INTERPRETATION_VALUE_SCHEMA
            ),
            report_input_problem_description=(
                REPORT_INPUT_PROBLEM_DESCRIPTION
            ),
        ),
        open_generation_backend=partial(
            E01UnixRunnerBackend,
            socket_path=str(_RUNNER_SOCKET_PATH),
            startup_timeout=config.runner.startup_timeout_seconds,
            request_timeout=config.runner.request_timeout_seconds,
            max_retries=config.max_retries,
        ),
    )
    return E01AnalysisProcessor(
        interpreter_endpoints=endpoints.endpoints,
        interpretation_timeout_seconds=(
            config.interpreter.interpretation_timeout_seconds
        ),
        generation_backend=generation_backend,
    )


def prepare_e01_binding(
    config: _E01BindingConfig,
) -> PreparedRuntimeActivation:
    endpoint_specs = _endpoint_specs(config.interpreter.call_policy)
    return PreparedRuntimeActivation(
        construct_owner=OpenAIChatGenerationRuntime,
        activate_owner=partial(
            _activate_owner,
            config=config,
            endpoint_specs=endpoint_specs,
        ),
    )


def _prepare_e01_binding_document(
    raw: bytes,
) -> PreparedRuntimeActivation:
    try:
        config = parse_e01_binding_config_v2(raw)
    except (TypeError, ValueError):
        raise AnalysisImplementationPreparationError(
            stage="binding_config",
            reason="invalid_configuration",
        ) from None
    return prepare_e01_binding(config)


def _endpoint_specs(policy: OpenAIChatCallPolicy) -> tuple[OpenAIChatEndpointSpec, ...]:
    # Local parsing failures may contain paths or configured endpoint material.
    # Export only the reviewed stage and reason codes to the generic process.
    try:
        return load_openai_chat_endpoint_specs(_INTERPRETER_CONFIG_PATH, policy)
    except ValueError:
        raise AnalysisImplementationPreparationError(
            stage="endpoint_specs",
            reason="invalid_configuration",
        ) from None


def _parse_failure_policy(raw: bytes) -> AnalysisFailurePolicy:
    """Export reviewed evidence instead of parser-controlled text."""

    try:
        return parse_e01_analysis_failure_policy(raw)
    except ValueError:
        raise AnalysisImplementationPreparationError(
            stage="failure_policy",
            reason="invalid_configuration",
        ) from None


E01_IMPLEMENTATION = AnalysisImplementation(
    identity=AnalysisImplementationIdentity(
        implementation_ref=IMPLEMENTATION_REF,
        analysis_kind_ref=ANALYSIS_KIND_REF,
    ),
    runner_requirement=RunnerContractRequirement(
        runner_ref=RUNNER_REF,
        runner_contract_id=RUNNER_CONTRACT_ID,
    ),
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=_parse_failure_policy,
    hello_description_path=Path(__file__).with_name("about") / "hello.md",
    prepare=partial(
        prepare_document_analysis_implementation,
        _E01_BINDING_DOCUMENT,
        _prepare_e01_binding_document,
    ),
)
