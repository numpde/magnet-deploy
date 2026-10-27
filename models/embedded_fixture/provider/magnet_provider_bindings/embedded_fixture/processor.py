"""Execute one deterministic runnerless analysis through generic contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from hashlib import sha256

from provider_core.analysis import AnalysisFailure, AnalysisSession, AnalysisSuccess, PreparedAnalysis
from provider_core.attempt_record import ProtectedEvidence
from magnet_provider.analysis_contract import AnalysisContractError, AnalysisOutcomeUnresolved, ClassifiedAnalysisFailure, RunAuthority
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider_bindings.embedded_fixture.analysis_failure_policy import (
    EmbeddedFixtureFailureKind,
)
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
)
from magnet_provider_bindings.embedded_fixture.identity import ANALYSIS_KIND_REF


RESULT_SCHEMA_ID = "magnet.embedded_fixture.result.v1"
MAX_RESULT_BYTES = 1024


class EmbeddedFixtureProcessor:
    def __init__(self, config: EmbeddedFixtureBindingConfig) -> None:
        self._config = config

    @property
    def analysis_kind_ref(self) -> str:
        return ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        return True

    def create_session(
        self, *, authority: RunAuthority,
        report_availability: Callable[[bool], Awaitable[bool]],
        wait_before_retry: Callable[[], Awaitable[bool]],
    ) -> AnalysisSession:
        return _EmbeddedSession(self._config, authority)


class _EmbeddedSession:
    def __init__(self, config, authority):
        self._config, self._authority = config, authority
        self._acknowledged = self._instructions = self._prepared = None
        self._retired = False

    async def prepare(self, acknowledged, instructions, *, report_condition):
        if self._retired or self._acknowledged is not None:
            raise RuntimeError("Cannot prepare embedded analysis: this session already accepted work or retired.")
        self._acknowledged, self._instructions = acknowledged, instructions
        identity = canonical_json_bytes({
            "input_fingerprint": instructions.identity.input_fingerprint,
            "job_ref": instructions.job_ref,
            "result_text": self._config.result_text,
        })
        self._evidence = ProtectedEvidence(
            "magnet.embedded_fixture.prepared.v1",
            canonical_json_bytes({"sha256": sha256(identity).hexdigest()}),
        )
        if not instructions.specification_text.strip():
            try:
                resolved = self._authority.failure_policy.resolve(
                    ClassifiedAnalysisFailure(EmbeddedFixtureFailureKind.BLANK_INPUT.value),
                )
            except AnalysisContractError as cause:
                raise AnalysisOutcomeUnresolved("Cannot publish embedded analysis failure: its classification has no matching reviewed publication rule.") from cause
            if resolved is None:
                raise AnalysisOutcomeUnresolved("Cannot publish embedded analysis failure: its reviewed policy requires retaining the Attempt.")
            return AnalysisFailure(resolved.failure_code, resolved.failure_message, self._evidence)
        self._prepared = PreparedAnalysis(self._evidence)
        return self._prepared

    async def execute(self, prepared, *, report_condition):
        if self._retired or prepared is not self._prepared or self._prepared is None:
            raise RuntimeError("Cannot execute embedded analysis: its original prepared handle is absent, consumed or retired.")
        self._prepared = None
        content = canonical_json_bytes({
            "job_ref": self._instructions.job_ref,
            "result_text": self._config.result_text,
            "schema_id": RESULT_SCHEMA_ID,
        })
        if self._authority.result_schema_id != RESULT_SCHEMA_ID or len(content) > self._authority.maximum_result_bytes:
            raise AnalysisOutcomeUnresolved("Cannot publish embedded analysis result: it exceeds the schema or byte allowance selected for this Attempt.")
        return AnalysisSuccess(RESULT_SCHEMA_ID, content, self._evidence)

    async def retire(self):
        self._retired = True
        self._prepared = None
