"""Declare the complete runnerless embedded-fixture implementation."""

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
    prepare_document_analysis_implementation,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
)
from magnet_provider.local_input import LocalDocumentSpec
from magnet_provider_bindings.embedded_fixture.analysis_failure_policy import (
    POLICY_PATH,
    parse_embedded_fixture_analysis_failure_policy,
)
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
    MAXIMUM_DOCUMENT_BYTES,
    parse_embedded_fixture_binding_config_v1,
)
from magnet_provider_bindings.embedded_fixture.identity import (
    ANALYSIS_KIND_REF,
    IMPLEMENTATION_REF,
)
from magnet_provider_bindings.embedded_fixture.processor import (
    MAX_RESULT_BYTES,
    RESULT_SCHEMA_ID,
)
from magnet_provider_bindings.embedded_fixture.runtime_owner import (
    EmbeddedFixtureRuntime,
)


_BINDING_DOCUMENT = LocalDocumentSpec(
    Path(
        f"/run/config/magnet-provider/implementations/"
        f"{IMPLEMENTATION_REF}.toml"
    ),
    MAXIMUM_DOCUMENT_BYTES,
)


def prepare_embedded_fixture_binding(
    config: EmbeddedFixtureBindingConfig,
) -> PreparedRuntimeActivation:
    return PreparedRuntimeActivation(
        construct_owner=EmbeddedFixtureRuntime,
        activate_owner=partial(_activate_owner, config=config),
    )


def _activate_owner(
    owner: AnalysisRuntimeOwner,
    *,
    config: EmbeddedFixtureBindingConfig,
) -> ProviderAnalysisProcessor:
    return cast(EmbeddedFixtureRuntime, owner).activate(config)


def _prepare_binding_document(raw: bytes) -> PreparedRuntimeActivation:
    try:
        config = parse_embedded_fixture_binding_config_v1(raw)
    except ValueError:
        raise AnalysisImplementationPreparationError(
            stage="binding_config",
            reason="invalid_configuration",
        ) from None
    return prepare_embedded_fixture_binding(config)


def _parse_failure_policy(raw: bytes) -> AnalysisFailurePolicy:
    try:
        return parse_embedded_fixture_analysis_failure_policy(raw)
    except ValueError:
        raise AnalysisImplementationPreparationError(
            stage="failure_policy",
            reason="invalid_configuration",
        ) from None


EMBEDDED_FIXTURE_IMPLEMENTATION = AnalysisImplementation(
    identity=AnalysisImplementationIdentity(
        implementation_ref=IMPLEMENTATION_REF,
        analysis_kind_ref=ANALYSIS_KIND_REF,
    ),
    runner_requirement=None,
    result_schema_id=RESULT_SCHEMA_ID,
    maximum_result_bytes=MAX_RESULT_BYTES,
    failure_policy_path=POLICY_PATH,
    parse_failure_policy=_parse_failure_policy,
    terminal_state_slot="terminal-intent.embedded-fixture.v1.json",
    hello_description_path=Path(__file__).with_name("about") / "hello.md",
    prepare=partial(
        prepare_document_analysis_implementation,
        _BINDING_DOCUMENT,
        _prepare_binding_document,
    ),
)
