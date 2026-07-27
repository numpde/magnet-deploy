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
from magnet_provider.controller import AnalysisFailurePolicy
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
    FAILURE_POLICY = "failure_policy"
    RUNTIME_POLICY = "runtime_policy"
    ENDPOINT_CALL_POLICY = "endpoint_call_policy"
    ENDPOINT_SPECS = "endpoint_specs"


@dataclass(frozen=True, slots=True, kw_only=True)
class E01RunnerPolicy:
    """Retain the timeout envelope of the selected E01 runner adapter."""

    startup_timeout_seconds: float
    request_timeout_seconds: float

    def __post_init__(self) -> None:
        startup = _runner_startup_timeout(self.startup_timeout_seconds)
        request = _positive_timeout(self.request_timeout_seconds, "runner request")
        object.__setattr__(self, "startup_timeout_seconds", startup)
        object.__setattr__(self, "request_timeout_seconds", request)


@dataclass(frozen=True, slots=True, kw_only=True)
class E01InterpreterPolicy:
    """Combine generic OpenAI call policy with E01's aggregate deadline."""

    call_policy: OpenAIChatCallPolicy
    interpretation_timeout_seconds: float

    def __post_init__(self) -> None:
        if type(self.call_policy) is not OpenAIChatCallPolicy:
            raise TypeError("call_policy must be an exact OpenAIChatCallPolicy")
        timeout = _positive_timeout(
            self.interpretation_timeout_seconds, "interpretation timeout"
        )
        object.__setattr__(self, "interpretation_timeout_seconds", timeout)


@dataclass(frozen=True, slots=True, kw_only=True)
class E01BindingConfig:
    """Retain the prepared timeout policy understood by the E01 binding."""

    runner: E01RunnerPolicy
    interpreter: E01InterpreterPolicy

    def __post_init__(self) -> None:
        if type(self.runner) is not E01RunnerPolicy:
            raise TypeError("runner must be an exact E01RunnerPolicy")
        if type(self.interpreter) is not E01InterpreterPolicy:
            raise TypeError("interpreter must be an exact E01InterpreterPolicy")


def _construct_runtime() -> E01Runtime:
    return E01Runtime()


def _prepare_runtime(
    runtime: AnalysisRuntime,
    *,
    config: E01BindingConfig,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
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
        runner_socket_path=_RUNNER_SOCKET_PATH,
        runner_startup_timeout_seconds=config.runner.startup_timeout_seconds,
        runner_request_timeout_seconds=config.runner.request_timeout_seconds,
    )


def _prepare_binding(
    config: CapabilityProcessConfig,
    analysis_contract: AnalysisContract,
) -> PreparedCapabilityBinding:
    e01_config = _legacy_binding_config(config)
    endpoint_specs = _endpoint_specs()
    return PreparedCapabilityBinding(
        identity=_IDENTITY,
        analysis_contract=analysis_contract,
        construct_runtime=_construct_runtime,
        prepare_runtime=partial(
            _prepare_runtime,
            config=e01_config,
            endpoint_specs=endpoint_specs,
        ),
    )


def _legacy_binding_config(config: CapabilityProcessConfig) -> E01BindingConfig:
    call_policy = _endpoint_call_policy(config)
    try:
        runner = E01RunnerPolicy(
            startup_timeout_seconds=config.runner_startup_timeout_seconds,
            request_timeout_seconds=config.runner_request_timeout_seconds,
        )
        interpreter = E01InterpreterPolicy(
            call_policy=call_policy,
            interpretation_timeout_seconds=config.interpretation_timeout_seconds,
        )
    except (TypeError, ValueError):
        raise CapabilityPreparationError(
            _PreparationStage.RUNTIME_POLICY.value,
            "invalid_configuration",
        ) from None
    return E01BindingConfig(runner=runner, interpreter=interpreter)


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
    prepare_binding=_prepare_binding,
    terminal_state_slot="terminal-intent.v1.json",
)
