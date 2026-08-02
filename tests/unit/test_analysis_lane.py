from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import unittest
from unittest.mock import Mock

from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
)
from magnet_provider.analysis_lane import ConfiguredAnalysisLane, RunningAnalysisLane
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    RunAuthority,
)
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


_ANALYSIS_KIND = "fixture_analysis"


class _Owner:
    async def interrupt(self) -> None:
        return None

    async def aclose(self) -> None:
        return None


class _Processor:
    def __init__(self, analysis_kind_ref: object = _ANALYSIS_KIND) -> None:
        self.analysis_kind_ref = analysis_kind_ref


class RunningAnalysisLaneTests(unittest.TestCase):
    def test_retains_exact_configured_authority_owner_and_processor(self) -> None:
        configured = _configured()
        authority = _authority()
        owner = _Owner()
        processor = _Processor()

        lane = RunningAnalysisLane(
            configured=configured,
            authority=authority,
            runtime_owner=owner,
            processor=processor,
        )

        self.assertIs(lane.configured, configured)
        self.assertIs(lane.authority, authority)
        self.assertIs(lane.runtime_owner, owner)
        self.assertIs(lane.processor, processor)
        self.assertIs(lane.identity, configured.implementation.identity)

    def test_rejects_authority_and_processor_kind_drift(self) -> None:
        cases = (
            (_authority("other_analysis"), _Processor()),
            (_authority(), _Processor("other_analysis")),
        )
        for authority, processor in cases:
            with self.subTest(processor=processor), self.assertRaisesRegex(
                ValueError, "analysis kind"
            ):
                RunningAnalysisLane(
                    configured=_configured(),
                    authority=authority,
                    runtime_owner=_Owner(),
                    processor=processor,
                )

    def test_rejects_missing_processor_kind_and_invalid_owner(self) -> None:
        with self.assertRaisesRegex(TypeError, "processor.analysis_kind_ref"):
            RunningAnalysisLane(
                configured=_configured(),
                authority=_authority(),
                runtime_owner=_Owner(),
                processor=object(),
            )
        owner = _Owner()
        owner.aclose = None
        with self.assertRaisesRegex(TypeError, "runtime.aclose"):
            RunningAnalysisLane(
                configured=_configured(),
                authority=_authority(),
                runtime_owner=owner,
                processor=_Processor(),
            )


def _configured() -> ConfiguredAnalysisLane:
    identity = AnalysisImplementationIdentity(
        "fixture", _ANALYSIS_KIND, "fixture_runner", "fixture.runner.v1"
    )
    implementation = AnalysisImplementation(
        identity=identity,
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy_path=Path("/reviewed/failure-policy.toml"),
        parse_failure_policy=Mock(),
        terminal_state_slot="terminal-intent.fixture.v1.json",
        hello_description_path=Path("/reviewed/about/hello.md"),
        prepare=Mock(),
    )
    policy = AnalysisLanePolicy(
        generation_id="fixture",
        generation_scope=CreatedAtWindow(datetime(2026, 7, 26, tzinfo=UTC)),
        feed_page_size=1,
        feed_maximum_pages=1,
        operational_poll_interval_seconds=1,
        maximum_cancellation_observation_gap_seconds=1,
        analysis_unavailable_initial_retry_interval_seconds=1,
        analysis_unavailable_maximum_retry_interval_seconds=1,
    )
    return ConfiguredAnalysisLane(implementation, policy)


def _authority(analysis_kind_ref: str = _ANALYSIS_KIND) -> RunAuthority:
    return RunAuthority(
        generation=RunGenerationIdentity(
            provider_ref="provider:nmr-core",
            analysis_kind_ref=analysis_kind_ref,
            generation_id="fixture",
            scope=CreatedAtWindow(datetime(2026, 7, 26, tzinfo=UTC)),
        ),
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy=AnalysisFailurePolicy(
            (AnalysisFailureRule("fixture_failure", None),)
        ),
    )


if __name__ == "__main__":
    unittest.main()
