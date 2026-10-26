"""Prove deterministic execution through the real generic processor port."""

from provider_core.job_input import FeedInputFacts, INPUT_SCHEMA

from hashlib import sha256
import unittest

from magnet_provider.attempt_progress import AttemptProgressPhase
from magnet_provider.analysis_contract import (
    AnalysisRequest,
    AnalysisSucceeded,
    ClassifiedAnalysisFailure,
)
from provider_core.job_input import VerifiedJobInput
from magnet_provider_bindings.embedded_fixture.analysis_failure_policy import (
    EmbeddedFixtureFailureKind,
)
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
)
from magnet_provider_bindings.embedded_fixture.processor import (
    EmbeddedFixtureProcessor,
)


class _Progress:
    def __init__(self) -> None:
        self.phases: list[AttemptProgressPhase] = []

    async def report(self, phase: AttemptProgressPhase, /) -> None:
        self.phases.append(phase)

    async def report_condition(self, _condition_code: str | None, /) -> None:
        raise AssertionError("fixture processor must not report conditions")


class EmbeddedFixtureProcessorTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_processor_returns_exact_canonical_result(self) -> None:
        processor = EmbeddedFixtureProcessor(
            EmbeddedFixtureBindingConfig("configured result")
        )
        progress = _Progress()

        self.assertTrue(await processor.ensure_ready())
        outcome = await processor.process(
            _request("fixture input"), progress=progress
        )

        self.assertIs(type(outcome), AnalysisSucceeded)
        self.assertEqual(outcome.result_schema_id, "magnet.embedded_fixture.result.v1")
        self.assertEqual(
            outcome.canonical_result,
            b'{"job_ref":"job:embedded-fixture",'
            b'"result_text":"configured result",'
            b'"schema_id":"magnet.embedded_fixture.result.v1"}',
        )
        self.assertEqual(
            progress.phases,
            [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING],
        )

    async def test_blank_input_uses_the_declared_failure(self) -> None:
        processor = EmbeddedFixtureProcessor(EmbeddedFixtureBindingConfig("result"))
        progress = _Progress()

        outcome = await processor.process(_request("   "), progress=progress)

        self.assertEqual(
            outcome,
            ClassifiedAnalysisFailure(
                EmbeddedFixtureFailureKind.BLANK_INPUT.value
            ),
        )
        self.assertEqual(progress.phases, [AttemptProgressPhase.PREPARING])

def _request(text: str) -> AnalysisRequest:
    exact = text.encode("utf-8")
    return AnalysisRequest(
        provider_attempt_key="embedded-fixture-attempt",
        job_input=VerifiedJobInput(
            identity=FeedInputFacts(
                job_ref="job:embedded-fixture",
                input_schema_id=INPUT_SCHEMA,
                input_fingerprint="sha256:" + sha256(exact).hexdigest(),
                input_byte_length=len(exact),
            ),
            specification_bytes=text.encode("utf-8"),
        ),
    )


if __name__ == "__main__":
    unittest.main()
