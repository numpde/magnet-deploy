"""Declare the complete provider-side E01 capability composition."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import cast

import httpx

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.capability_definition import CapabilityDefinition
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatCallPolicy,
    OpenAIChatEndpointSpec,
    bind_openai_chat_endpoints,
    load_openai_chat_endpoint_specs,
)
from magnet_provider.startup_documents import CapabilityProcessConfig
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


_INTERPRETER_CONFIG_DIRECTORY = Path(
    "/run/secrets/magnet-provider/openai-chat-completions.d"
)
_RUNNER_SOCKET_PATH = "/run/magnet/runner.sock"


def _construct_runtime() -> E01Runtime:
    return E01Runtime()


def _prepare_runtime(
    runtime: AnalysisRuntime,
    config: CapabilityProcessConfig,
) -> None:
    e01_runtime = cast(E01Runtime, runtime)
    endpoint_specs, call_policy = _prepare_endpoint_binding(config)
    e01_runtime.prepare(
        bind_interpreter_endpoints=partial(
            bind_openai_chat_endpoints,
            endpoint_specs,
            call_policy,
        ),
        interpretation_timeout_seconds=config.interpretation_timeout_seconds,
        runner_socket_path=_RUNNER_SOCKET_PATH,
        runner_startup_timeout_seconds=config.runner_startup_timeout_seconds,
        runner_request_timeout_seconds=config.runner_request_timeout_seconds,
    )


def _validate_startup(
    config: CapabilityProcessConfig,
    *,
    interpreter_http: httpx.AsyncClient,
) -> None:
    endpoint_specs, call_policy = _prepare_endpoint_binding(config)
    bind_openai_chat_endpoints(
        endpoint_specs,
        call_policy,
        http_client=interpreter_http,
    )


def _prepare_endpoint_binding(
    config: CapabilityProcessConfig,
) -> tuple[tuple[OpenAIChatEndpointSpec, ...], OpenAIChatCallPolicy]:
    policy = OpenAIChatCallPolicy(
        request_timeout_seconds=config.interpreter_request_timeout_seconds,
        turn_timeout_seconds=config.interpreter_turn_timeout_seconds,
    )
    specs = load_openai_chat_endpoint_specs(_INTERPRETER_CONFIG_DIRECTORY)
    return specs, policy


E01_CAPABILITY = CapabilityDefinition(
    identity=CapabilityIdentity(
        key="e01",
        analysis_kind_ref=E01_ANALYSIS_KIND_REF,
        runner_ref=RUNNER_REF,
        runner_contract_id=RUNNER_CONTRACT_ID,
    ),
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=parse_e01_analysis_failure_policy,
    construct_runtime=_construct_runtime,
    prepare_runtime=_prepare_runtime,
    validate_startup=_validate_startup,
    terminal_state_slot="terminal-intent.v1.json",
)
