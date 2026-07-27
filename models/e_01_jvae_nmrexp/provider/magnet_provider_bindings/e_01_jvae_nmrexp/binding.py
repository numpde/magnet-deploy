"""Declare the complete provider-side E01 capability composition."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from functools import partial
import math
from pathlib import Path
from typing import cast

from magnet_provider.analysis_capability import CapabilityIdentity
from magnet_provider.analysis_runtime import AnalysisRuntime
from magnet_provider.capability_definition import (
    AnalysisContract,
    CapabilityPreparationError,
    CapabilityDefinition,
    PreparedCapabilityBinding,
)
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
_MAX_RUNNER_STARTUP_SECONDS = 45.0
_IDENTITY = CapabilityIdentity(
    key="e01",
    analysis_kind_ref=E01_ANALYSIS_KIND_REF,
    runner_ref=RUNNER_REF,
    runner_contract_id=RUNNER_CONTRACT_ID,
)


class _PreparationStage(str, Enum):
    RUNTIME_POLICY = "runtime_policy"
    ENDPOINT_CALL_POLICY = "endpoint_call_policy"
    ENDPOINT_SPECS = "endpoint_specs"


@dataclass(frozen=True, slots=True, kw_only=True)
class _E01RuntimePolicy:
    interpretation_timeout_seconds: float
    runner_startup_timeout_seconds: float
    runner_request_timeout_seconds: float

    def __post_init__(self) -> None:
        interpretation = _positive_timeout(
            self.interpretation_timeout_seconds,
            "interpretation timeout",
        )
        startup = _runner_startup_timeout(self.runner_startup_timeout_seconds)
        request = _positive_timeout(
            self.runner_request_timeout_seconds,
            "runner request timeout",
        )
        object.__setattr__(self, "interpretation_timeout_seconds", interpretation)
        object.__setattr__(self, "runner_startup_timeout_seconds", startup)
        object.__setattr__(self, "runner_request_timeout_seconds", request)


def _construct_runtime() -> E01Runtime:
    return E01Runtime()


def _prepare_runtime(
    runtime: AnalysisRuntime,
    *,
    policy: _E01RuntimePolicy,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
    call_policy: OpenAIChatCallPolicy,
) -> None:
    e01_runtime = cast(E01Runtime, runtime)
    e01_runtime.prepare(
        bind_interpreter_endpoints=partial(
            bind_openai_chat_endpoints,
            endpoint_specs,
            call_policy,
        ),
        interpretation_timeout_seconds=policy.interpretation_timeout_seconds,
        runner_socket_path=_RUNNER_SOCKET_PATH,
        runner_startup_timeout_seconds=policy.runner_startup_timeout_seconds,
        runner_request_timeout_seconds=policy.runner_request_timeout_seconds,
    )


def _prepare_binding(
    config: CapabilityProcessConfig,
    analysis_contract: AnalysisContract,
) -> PreparedCapabilityBinding:
    runtime_policy = _runtime_policy(config)
    endpoint_specs, call_policy = _prepare_endpoint_binding(config)
    return PreparedCapabilityBinding(
        identity=_IDENTITY,
        analysis_contract=analysis_contract,
        construct_runtime=_construct_runtime,
        prepare_runtime=partial(
            _prepare_runtime,
            policy=runtime_policy,
            endpoint_specs=endpoint_specs,
            call_policy=call_policy,
        ),
    )


def _runtime_policy(config: CapabilityProcessConfig) -> _E01RuntimePolicy:
    try:
        return _E01RuntimePolicy(
            interpretation_timeout_seconds=config.interpretation_timeout_seconds,
            runner_startup_timeout_seconds=config.runner_startup_timeout_seconds,
            runner_request_timeout_seconds=config.runner_request_timeout_seconds,
        )
    except ValueError:
        raise CapabilityPreparationError(
            _PreparationStage.RUNTIME_POLICY.value,
            "invalid_configuration",
        ) from None


def _positive_timeout(value: object, name: str) -> float:
    try:
        valid = type(value) in (int, float) and math.isfinite(value) and value > 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and positive")
    return float(value)


def _runner_startup_timeout(value: object) -> float:
    timeout = _positive_timeout(value, "runner startup timeout")
    if timeout > _MAX_RUNNER_STARTUP_SECONDS:
        raise ValueError("runner startup timeout exceeds the E01 maximum")
    return timeout


def _prepare_endpoint_binding(
    config: CapabilityProcessConfig,
) -> tuple[tuple[OpenAIChatEndpointSpec, ...], OpenAIChatCallPolicy]:
    policy = _endpoint_call_policy(config)
    specs = _endpoint_specs()
    return specs, policy


def _endpoint_call_policy(config: CapabilityProcessConfig) -> OpenAIChatCallPolicy:
    try:
        return OpenAIChatCallPolicy(
            request_timeout_seconds=config.interpreter_request_timeout_seconds,
            turn_timeout_seconds=config.interpreter_turn_timeout_seconds,
        )
    except ValueError:
        raise CapabilityPreparationError(
            _PreparationStage.ENDPOINT_CALL_POLICY.value,
            "invalid_configuration",
        ) from None


def _endpoint_specs() -> tuple[OpenAIChatEndpointSpec, ...]:
    # Local parsing failures may contain paths or configured endpoint material.
    # Export only the reviewed stage and reason codes to the generic process.
    try:
        return load_openai_chat_endpoint_specs(_INTERPRETER_CONFIG_DIRECTORY)
    except ValueError:
        raise CapabilityPreparationError(
            _PreparationStage.ENDPOINT_SPECS.value,
            "invalid_configuration",
        ) from None


E01_CAPABILITY = CapabilityDefinition(
    identity=_IDENTITY,
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=parse_e01_analysis_failure_policy,
    prepare_binding=_prepare_binding,
    terminal_state_slot="terminal-intent.v1.json",
)
