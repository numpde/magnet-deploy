"""Run selected-Job decision code with a supplied result from ``run_one``.

These tests do not repeat HTTP, model, or terminal-delivery campaigns. They
check what the lane does after one of those campaigns returns or fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import ContextManager
from unittest.mock import AsyncMock, patch

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisOutcome,
    AnalysisRequest,
    RunAuthority,
)
from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
)
from magnet_provider.analysis_lane import ConfiguredAnalysisLane, RunningAnalysisLane
from magnet_provider.attempt_identity import provider_attempt_key
from magnet_provider.attempt_progress import AttemptProgressReporter
from magnet_provider.controller import SelectedJobDisposition, run_selected_job
from magnet_provider.job_feed import SelectedJob
from magnet_provider.job_input import AdmittedFeedInputFacts
from magnet_provider.provider_attempt_recovery import ProviderAttemptOwnership
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_status import ProviderHoldStatus
from magnet_provider.run_generation import (
    CreatedAtWindow,
    RunGenerationIdentity,
    run_generation_fingerprint,
)


IMPLEMENTATION_REF = "fixture"
ANALYSIS_KIND_REF = "fixture_analysis"
JOB_REF = "job:fixture"
INPUT_FINGERPRINT = "sha256:" + "4" * 64
_GENERATION = RunGenerationIdentity(
    provider_ref="provider:fixture",
    analysis_kind_ref=ANALYSIS_KIND_REF,
    generation_id="fixture-generation",
    scope=CreatedAtWindow(datetime(2026, 8, 1, tzinfo=UTC)),
)
PROVIDER_ATTEMPT_KEY = provider_attempt_key(
    provider_ref=_GENERATION.provider_ref,
    run_generation_fingerprint=run_generation_fingerprint(_GENERATION),
    job_ref=JOB_REF,
    input_fingerprint=INPUT_FINGERPRINT,
)
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
TERMINAL_COMMAND_SHA256 = "sha256:" + "3" * 64


class ObservedLaneStatus:
    """Record status changes made while deciding one selected Job.

    By default, publishing a hold also signals shutdown so a test can finish.
    An ordering test can require an explicit shutdown instead.
    """

    def __init__(
        self,
        *,
        wait_for_explicit_shutdown: bool = False,
        effect_order: list[str] | None = None,
    ) -> None:
        self.stop_event = asyncio.Event()
        self.attempt_observation_available: bool | None = None
        self.analysis_available: bool | None = None
        self.terminal_redelivery_active: bool | None = None
        self.feed_available: bool | None = None
        self.hold_status: ProviderHoldStatus | None = None
        self.hold_status_published = asyncio.Event()
        self._wait_for_explicit_shutdown = wait_for_explicit_shutdown
        self._effect_order = effect_order

    # The real controller validates these capabilities before run_one returns;
    # the disposition scenarios do not otherwise need to publish them.
    def set_attempt_observation_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        _require_fixture_implementation(implementation_ref)
        self.attempt_observation_available = available

    def set_analysis_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        _require_fixture_implementation(implementation_ref)
        self.analysis_available = available

    def set_terminal_redelivery(
        self, implementation_ref: str, active: bool, /
    ) -> None:
        _require_fixture_implementation(implementation_ref)
        self.terminal_redelivery_active = active

    def set_feed_available(
        self, implementation_ref: str, available: bool, /
    ) -> None:
        _require_fixture_implementation(implementation_ref)
        self.feed_available = available

    def set_hold(
        self,
        *,
        implementation_ref: str,
        status: ProviderHoldStatus,
    ) -> None:
        _require_fixture_implementation(implementation_ref)
        self.hold_status = status
        if self._effect_order is not None:
            self._effect_order.append("hold status published")
        self.hold_status_published.set()
        if not self._wait_for_explicit_shutdown:
            self.stop_event.set()


class _RuntimeOwner:
    async def interrupt(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class _ReadyProcessor:
    analysis_kind_ref = ANALYSIS_KIND_REF

    async def ensure_ready(self) -> bool:
        return True

    async def process(
        self,
        _request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        del progress
        raise AssertionError("processor execution was not expected")


def selected_job() -> SelectedJob:
    """Create the fixed Job used by these lane-decision scenarios."""

    return SelectedJob(
        input_facts=AdmittedFeedInputFacts(
            job_ref=JOB_REF,
            input_schema_id="nmr.job.specification.text.v1",
            input_fingerprint=INPUT_FINGERPRINT,
            input_byte_length=10,
        ),
        analysis_kind_ref=ANALYSIS_KIND_REF,
        created_at=datetime(2026, 8, 21, tzinfo=UTC),
    )


def running_lane() -> RunningAnalysisLane:
    """Create a ready lane whose processor must remain unused in these scenarios."""

    identity = AnalysisImplementationIdentity(
        IMPLEMENTATION_REF,
        ANALYSIS_KIND_REF,
    )
    policy = AnalysisLanePolicy(
        generation_id="fixture-generation",
        generation_scope=CreatedAtWindow(datetime(2026, 8, 1, tzinfo=UTC)),
        feed_page_size=10,
        feed_maximum_pages=2,
        operational_poll_interval_seconds=5,
        maximum_cancellation_observation_gap_seconds=45,
        analysis_unavailable_initial_retry_interval_seconds=5,
        analysis_unavailable_maximum_retry_interval_seconds=60,
    )
    implementation = AnalysisImplementation(
        identity=identity,
        runner_requirement=None,
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy_path=Path("/fixture/failure-policy.toml"),
        parse_failure_policy=_parse_failure_policy,
        hello_description_path=Path("/fixture/hello.md"),
        prepare=_preparation_was_not_expected,
    )
    authority = RunAuthority(
        generation=_GENERATION,
        result_schema_id=implementation.result_schema_id,
        maximum_result_bytes=implementation.maximum_result_bytes,
        failure_policy=_parse_failure_policy(b""),
    )
    return RunningAnalysisLane(
        configured=ConfiguredAnalysisLane(implementation, policy),
        authority=authority,
        runtime_owner=_RuntimeOwner(),
        processor=_ReadyProcessor(),
    )


async def run_selected_job_with_lifecycle_outcome(
    outcome: object,
    /,
    *,
    status_board: ObservedLaneStatus,
    forced_shutdown: asyncio.Event | None = None,
    pace: Callable[[asyncio.Event | None, float], Awaitable[bool]] | None = None,
    event_logging_snapshot: ProviderEventLogging | None = None,
) -> SelectedJobDisposition:
    """Run the real lane decision after ``run_one`` returns ``outcome``."""

    return await _run_selected_job_script(
        AsyncMock(return_value=outcome),
        forced_shutdown=forced_shutdown,
        status_board=status_board,
        pace=pace,
        event_logging_snapshot=event_logging_snapshot,
    )


async def run_selected_job_with_lifecycle_error(
    error: BaseException,
    /,
    *,
    status_board: ObservedLaneStatus,
    forced_shutdown: asyncio.Event | None = None,
    pace: Callable[[asyncio.Event | None, float], Awaitable[bool]] | None = None,
    event_logging_snapshot: ProviderEventLogging | None = None,
) -> SelectedJobDisposition:
    """Run the real lane decision after ``run_one`` raises ``error``."""

    return await _run_selected_job_script(
        AsyncMock(side_effect=error),
        forced_shutdown=forced_shutdown,
        status_board=status_board,
        pace=pace,
        event_logging_snapshot=event_logging_snapshot,
    )


async def _run_selected_job_script(
    run_one: AsyncMock,
    *,
    forced_shutdown: asyncio.Event | None,
    status_board: ObservedLaneStatus,
    pace: Callable[[asyncio.Event | None, float], Awaitable[bool]] | None,
    event_logging_snapshot: ProviderEventLogging | None,
) -> SelectedJobDisposition:
    """Replace only ``run_one``; keep status, pacing, holds, and shutdown real."""

    scripted_pace = _unexpected_pace if pace is None else pace
    logging_context: ContextManager[object] = (
        nullcontext()
        if event_logging_snapshot is None
        else patch(
            "magnet_provider.controller.ProviderEventLogging.load",
            return_value=event_logging_snapshot,
        )
    )
    with logging_context, patch("magnet_provider.controller.run_one", run_one):
        disposition = await run_selected_job(
            selected_job(),
            lane=running_lane(),
            provider_client=object(),
            status_board=status_board,
            forced_shutdown=(
                asyncio.Event() if forced_shutdown is None else forced_shutdown
            ),
            pace=scripted_pace,
            attempt_ownership=ProviderAttemptOwnership(),
        )
    return disposition


def event_logging_that_records_reconciliation(
    effect_order: list[str],
    /,
) -> ProviderEventLogging:
    """Record when the reconciliation event is emitted without changing its fields."""

    loaded = ProviderEventLogging.load()
    return ProviderEventLogging(
        _destinations={
            **loaded._destinations,
            _events.ReconciliationRequired: lambda _message: effect_order.append(
                "reconciliation event emitted"
            ),
        }
    )


def _require_fixture_implementation(implementation_ref: str) -> None:
    if implementation_ref != IMPLEMENTATION_REF:
        raise AssertionError(
            "selected-Job status was published for the wrong implementation"
        )


def _parse_failure_policy(_raw: bytes) -> AnalysisFailurePolicy:
    return AnalysisFailurePolicy((AnalysisFailureRule("fixture_failure", None),))


def _preparation_was_not_expected() -> object:
    raise AssertionError("runtime preparation was not expected")


async def _unexpected_pace(
    _interrupt: asyncio.Event | None,
    _interval: float,
) -> bool:
    raise AssertionError("pacing was not expected")
