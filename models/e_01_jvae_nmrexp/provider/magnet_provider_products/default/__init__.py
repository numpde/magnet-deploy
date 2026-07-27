"""The deployed provider product."""

from functools import partial

from magnet_provider.capability_lane import CapabilityLaneSpec
from magnet_provider.openai_chat_interpreter import OpenAIChatCallPolicy
from magnet_provider.provider_product import ProviderExecutionPlan, ProviderProduct
from magnet_provider.startup_documents import (
    CapabilityProcessConfig,
    ProviderProcessConfig,
    parse_provider_process_config,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01BindingConfig,
    E01InterpreterPolicy,
    E01RunnerPolicy,
    E01_CAPABILITY,
    prepare_e01_binding,
)


def _decode_config(
    raw: bytes,
    *,
    maximum_shutdown_drain_seconds: float,
) -> ProviderExecutionPlan:
    """Adapt the deployed singleton v1 document into an executable product plan."""

    legacy = parse_provider_process_config(
        raw,
        maximum_shutdown_drain_seconds=maximum_shutdown_drain_seconds,
    )
    return ProviderExecutionPlan(
        shared=legacy.shared,
        lanes=(_legacy_lane(legacy),),
    )


def _legacy_lane(config: ProviderProcessConfig) -> CapabilityLaneSpec:
    binding = _legacy_e01_config(config.capability)
    # Decoding validates E01 policy but leaves policy files, endpoint secrets,
    # and runtime resources untouched until this lane is prepared after recovery.
    return CapabilityLaneSpec(
        definition=E01_CAPABILITY,
        policy=config.lane,
        prepare_binding=partial(prepare_e01_binding, binding),
    )


def _legacy_e01_config(config: CapabilityProcessConfig) -> E01BindingConfig:
    try:
        return E01BindingConfig(
            runner=_legacy_runner_policy(config),
            interpreter=_legacy_interpreter_policy(config),
        )
    except ValueError:
        raise ValueError("provider configuration E01 policy is invalid") from None


def _legacy_runner_policy(config: CapabilityProcessConfig) -> E01RunnerPolicy:
    return E01RunnerPolicy(
        startup_timeout_seconds=config.runner_startup_timeout_seconds,
        request_timeout_seconds=config.runner_request_timeout_seconds,
    )


def _legacy_interpreter_policy(
    config: CapabilityProcessConfig,
) -> E01InterpreterPolicy:
    call_policy = OpenAIChatCallPolicy(
        request_timeout_seconds=config.interpreter_request_timeout_seconds,
        turn_timeout_seconds=config.interpreter_turn_timeout_seconds,
    )
    return E01InterpreterPolicy(
        call_policy=call_policy,
        interpretation_timeout_seconds=config.interpretation_timeout_seconds,
    )


PRODUCT = ProviderProduct(
    capabilities=(E01_CAPABILITY,),
    decode_config=_decode_config,
)
