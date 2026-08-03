"""Execute one deterministic runnerless analysis through generic contracts."""

from __future__ import annotations

from magnet_provider.analysis_contract import (
    AnalysisOutcome,
    AnalysisRequest,
    AnalysisSucceeded,
    ClassifiedAnalysisFailure,
)
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    AttemptProgressReporter,
)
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
        if type(config) is not EmbeddedFixtureBindingConfig:
            raise TypeError("config must be an EmbeddedFixtureBindingConfig")
        self._config = config

    @property
    def analysis_kind_ref(self) -> str:
        return ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        return True

    async def process(
        self,
        request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        if type(request) is not AnalysisRequest:
            raise TypeError("request must be an AnalysisRequest")
        await progress.report(AttemptProgressPhase.PREPARING)
        if not request.job_input.specification_text.strip():
            return ClassifiedAnalysisFailure(
                EmbeddedFixtureFailureKind.BLANK_INPUT.value
            )
        await progress.report(AttemptProgressPhase.RUNNING)
        return AnalysisSucceeded(
            RESULT_SCHEMA_ID,
            canonical_json_bytes(
                {
                    "job_ref": request.job_input.job_ref,
                    "result_text": self._config.result_text,
                    "schema_id": RESULT_SCHEMA_ID,
                }
            ),
        )
