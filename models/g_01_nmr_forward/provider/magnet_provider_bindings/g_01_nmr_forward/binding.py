"""Compose shared OpenAI interpretation with G01's existing runner owner.

E02 supplies endpoint preparation and shared HTTP cleanup precedent. G01 owns
its strict extraction capability and prediction boot; generic provider code
still owns Job admission, Attempts and publication.
"""

from functools import partial
from pathlib import Path
from typing import cast

from magnet_provider.analysis_contract import AnalysisFailurePolicy, ProviderAnalysisProcessor
from magnet_provider.analysis_implementation import (
    AnalysisImplementation, AnalysisImplementationIdentity,
    AnalysisImplementationPreparationError, RunnerContractRequirement,
    prepare_document_analysis_implementation,
)
from magnet_provider.analysis_runtime import AnalysisRuntimeOwner, PreparedRuntimeActivation
from magnet_provider.local_input import LocalDocumentSpec
from magnet_provider_bindings.g_01_nmr_forward.analysis_failure_policy import (
    POLICY_PATH, parse_analysis_failure_policy,
)
from magnet_provider_bindings.g_01_nmr_forward.binding_config_v2 import (
    BindingConfig, MAXIMUM_DOCUMENT_BYTES, parse_binding_config_v2,
)
from magnet_provider.openai_chat_generation_runtime import OpenAIChatGenerationRuntime
from magnet_provider.openai_chat_interpreter import (
    OpenAIChatEndpointSpec, bind_openai_chat_endpoints, load_openai_chat_endpoint_specs,
)
from magnet_provider_bindings.g_01_nmr_forward.identity import ANALYSIS_KIND_REF, IMPLEMENTATION_REF
from magnet_provider_bindings.g_01_nmr_forward.processor import (
    AnalysisProcessor, UnixRunnerBackend, MAX_RESULT_BYTES, RESULT_SCHEMA_ID,
    SUBMIT_INTERPRETATION_DESCRIPTION, SUBMIT_INTERPRETATION_STRICT, submit_interpretation_value_schema,
    REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
)
from magnet_runner_contracts.runner_g_01_nmr_forward.identity import (
    RUNNER_REF, RUNNER_CONTRACT_ID, RUNNER_SOCKET_NAME,
)


_BINDING_DOCUMENT = LocalDocumentSpec(
    Path(f"/run/config/magnet-provider/implementations/{IMPLEMENTATION_REF}.toml"),
    MAXIMUM_DOCUMENT_BYTES,
)
_RUNNER_SOCKET_PATH = Path("/run/magnet/implementations") / IMPLEMENTATION_REF / RUNNER_SOCKET_NAME


def prepare_binding(config: BindingConfig, /) -> PreparedRuntimeActivation:
    """Snapshot endpoint configuration before creating the resource-free owner."""

    try:
        endpoint_specs = load_openai_chat_endpoint_specs(
            config.endpoint_config_directory,
        )
    except ValueError:
        raise AnalysisImplementationPreparationError(
            stage="endpoint_specs", reason="invalid_configuration",
        ) from None
    return PreparedRuntimeActivation(
        construct_owner=OpenAIChatGenerationRuntime,
        activate_owner=partial(_activate_owner, config=config, endpoint_specs=endpoint_specs),
    )


def _activate_owner(
    owner: AnalysisRuntimeOwner, /, *, config: BindingConfig,
    endpoint_specs: tuple[OpenAIChatEndpointSpec, ...],
) -> ProviderAnalysisProcessor:
    runtime = cast(OpenAIChatGenerationRuntime, owner)
    endpoints, backend = runtime.acquire(
        bind_interpreter_endpoints=partial(
            bind_openai_chat_endpoints, endpoint_specs,
            submit_interpretation_description=SUBMIT_INTERPRETATION_DESCRIPTION,
            submit_interpretation_strict=SUBMIT_INTERPRETATION_STRICT,
            submit_interpretation_value_schema=submit_interpretation_value_schema(),
            report_interpretation_problem_description=REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
        ),
        open_generation_backend=partial(
            UnixRunnerBackend, socket_path=str(_RUNNER_SOCKET_PATH),
            startup_timeout=config.startup_timeout_seconds,
            request_timeout=config.request_timeout_seconds,
        ),
    )
    return AnalysisProcessor(
        analysis_kind_ref=ANALYSIS_KIND_REF, interpreter_endpoints=endpoints,
        interpretation_timeout_seconds=config.interpretation_timeout_seconds,
        runner_backend=backend,
    )


def _prepare_binding_document(raw: bytes) -> PreparedRuntimeActivation:
    """Keep parser/document content out of the generic startup diagnostic."""

    try:
        config = parse_binding_config_v2(raw)
    except (TypeError, ValueError):
        raise AnalysisImplementationPreparationError(
            stage="binding_config", reason="invalid_configuration",
        ) from None
    return prepare_binding(config)


def _parse_failure_policy(raw: bytes) -> AnalysisFailurePolicy:
    """Expose only safe preparation codes, including fixed-pair validation errors."""

    try:
        return parse_analysis_failure_policy(raw)
    except (TypeError, ValueError):
        raise AnalysisImplementationPreparationError(
            stage="failure_policy", reason="invalid_configuration",
        ) from None


IMPLEMENTATION = AnalysisImplementation(
    identity=AnalysisImplementationIdentity(
        implementation_ref=IMPLEMENTATION_REF, analysis_kind_ref=ANALYSIS_KIND_REF,
    ),
    runner_requirement=RunnerContractRequirement(
        runner_ref=RUNNER_REF, runner_contract_id=RUNNER_CONTRACT_ID,
    ),
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=_parse_failure_policy,
    hello_description_path=Path(__file__).with_name("about") / "hello.md",
    prepare=partial(prepare_document_analysis_implementation, _BINDING_DOCUMENT, _prepare_binding_document),
)
