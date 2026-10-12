"""Declare G01's forward-prediction binding and resource-free activation plan.

Copy the declaration/document seam from
models/e_02_ch_nmrexp/provider/magnet_provider_bindings/e_02_ch_nmrexp/binding.py,
without its interpreter. magnet_provider.analysis_implementation's
prepare_document_analysis_implementation owns the bounded regular-file snapshot;
this module owns its meaning. Public catalog activation and a provider product
remain separate consumers, not implied by this binding.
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
from magnet_provider_bindings.g_01_nmr_forward.binding_config_v1 import (
    BindingConfig, MAXIMUM_DOCUMENT_BYTES, parse_binding_config_v1,
)
from magnet_provider_bindings.g_01_nmr_forward.identity import ANALYSIS_KIND_REF, IMPLEMENTATION_REF
from magnet_provider_bindings.g_01_nmr_forward.processor import (
    AnalysisProcessor, MAX_RESULT_BYTES, RESULT_SCHEMA_ID,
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
    """Retain a resource-free factory for the single closable processor owner."""

    # processor.AnalysisProcessor.__init__ cites the pinned CPython sources:
    # constructing it opens no pipe/socket and starts no connector thread.
    # magnet_provider.analysis_lane_service.AnalysisLaneService.activate records
    # this owner before activate_owner; readiness later calls
    # magnet_provider.single_runner_boot_owner.SingleRunnerBootOwner._open.
    # The processor already closes that lifetime; another owner would mirror it.
    return PreparedRuntimeActivation(
        construct_owner=partial(
            AnalysisProcessor, analysis_kind_ref=ANALYSIS_KIND_REF,
            socket_path=str(_RUNNER_SOCKET_PATH),
            startup_timeout=config.startup_timeout_seconds,
            request_timeout=config.request_timeout_seconds,
        ),
        activate_owner=_activate_owner,
    )


def _activate_owner(owner: AnalysisRuntimeOwner, /) -> ProviderAnalysisProcessor:
    """Return the already-registered processor without acquiring another child."""

    return cast(AnalysisProcessor, owner)


def _prepare_binding_document(raw: bytes) -> PreparedRuntimeActivation:
    """Keep parser/document content out of the generic startup diagnostic."""

    try:
        config = parse_binding_config_v1(raw)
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
