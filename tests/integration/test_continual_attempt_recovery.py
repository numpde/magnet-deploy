"""Specify continual Attempt recovery beside disposable-provider work.

Inventory outages and an initially empty inventory do not gate lane admission.
The live process protects its own Attempt only for the duration of its claim.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import magnet_provider.controller as _controller
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane import RunningAnalysisLane
from magnet_provider.attempt_outcome import (
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    PreparedAttemptFail,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    InProgressExecutionAttempt,
)
from magnet_provider.job_feed import SelectedJob
from magnet_provider.job_input import AdmittedFeedInputFacts
from magnet_provider.provider_process import _run_provider_lifecycle
from magnet_provider.provider_pacing import ProviderPace
from magnet_provider.provider_product import ConfiguredProvider
from magnet_provider.provider_status import ProviderStatusBoard
from magnet_provider.run_outcome import (
    CompleteDeliveryUncertainty,
    StartCommitUnresolved,
    TerminalDeliveryEvidenceReason,
)

import test_provider_process as _process_fixture


_PREDECESSOR_KEY = "magnet-provider.v1:" + "a" * 64
_CURRENT_KEY = "magnet-provider.v1:" + "c" * 64
_OBSERVATION_TIMEOUT_SECONDS = 0.5
_SCENARIO_TIMEOUT_SECONDS = 1.0


class _RuntimeOwner:
    async def interrupt(self) -> None:
        pass

    async def aclose(self) -> None:
        pass


class _ReadyProcessor:
    def __init__(self, analysis_kind_ref: str) -> None:
        self.analysis_kind_ref = analysis_kind_ref

    async def ensure_ready(self) -> bool:
        return True

    async def process(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("analysis was not expected")


def _running_lane(configured: ConfiguredProvider) -> RunningAnalysisLane:
    lane = configured.lanes[0]
    return RunningAnalysisLane(
        configured=lane,
        authority=_process_fixture._fixture_authority(lane.implementation),
        runtime_owner=_RuntimeOwner(),
        processor=_ReadyProcessor(
            lane.implementation.identity.analysis_kind_ref
        ),
    )


def _selected_job(analysis_kind_ref: str) -> SelectedJob:
    return SelectedJob(
        input_facts=AdmittedFeedInputFacts(
            job_ref="job:current",
            input_schema_id="nmr.job.specification.text.v1",
            input_fingerprint="sha256:" + "9" * 64,
            input_byte_length=10,
        ),
        analysis_kind_ref=analysis_kind_ref,
        created_at=datetime(2026, 8, 10, tzinfo=UTC),
    )


def _attempt(
    provider_attempt_key: str,
    *,
    execution_attempt_ref: str,
    job_ref: str,
    analysis_kind_ref: str,
) -> InProgressExecutionAttempt:
    return InProgressExecutionAttempt(
        analysis_kind_ref=analysis_kind_ref,
        execution_attempt_ref=execution_attempt_ref,
        job_ref=job_ref,
        provider_attempt_key=provider_attempt_key,
        started_at=datetime(2026, 8, 10, tzinfo=UTC),
    )


class _MutableAttemptAPI(_process_fixture._TrackedProviderClient):
    """Expose mutable API facts to lane and Attempt-recovery work."""

    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.attempts: dict[str, InProgressExecutionAttempt] = {}
        self.inventory_script: list[object] = []
        self.inventory_reads = 0
        self.failed_keys: list[str] = []
        self.read_gate: asyncio.Event | None = None
        self.fail_gate: asyncio.Event | None = None
        self.fail_started = asyncio.Event()

    async def read_execution_attempt_inventory_page(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> object:
        self._events.append("inventory")
        self.inventory_reads += 1
        if self.inventory_script:
            return self.inventory_script.pop(0)
        self._events.extend(
            f"inventory:{provider_attempt_key}"
            for provider_attempt_key in self.attempts
        )
        return ExecutionAttemptInventoryPage(
            attempts=tuple(self.attempts.values()),
            next_cursor=None,
        )

    async def read_execution_attempt(
        self,
        execution_attempt_ref: str,
        /,
    ) -> object:
        item = next(
            (
                candidate
                for candidate in self.attempts.values()
                if candidate.execution_attempt_ref == execution_attempt_ref
            ),
            None,
        )
        if item is None:
            raise AssertionError("the scenario read an absent Attempt")
        self._events.append(f"read:{item.provider_attempt_key}")
        if self.read_gate is not None:
            await self.read_gate.wait()
        return canonical_json_bytes(
            {
                "execution_attempt_ref": item.execution_attempt_ref,
                "job_ref": item.job_ref,
                "job_state": "open",
                "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
                "state": "in_progress",
            }
        )

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> object:
        item = next(
            candidate
            for candidate in self.attempts.values()
            if candidate.execution_attempt_ref == command.execution_attempt_ref
        )
        self._events.append(f"fail:{item.provider_attempt_key}")
        self.fail_started.set()
        if self.fail_gate is not None:
            await self.fail_gate.wait()
        self.failed_keys.append(item.provider_attempt_key)
        del self.attempts[item.provider_attempt_key]
        return canonical_json_bytes(
            {
                "committed_at": "2026-08-10T12:00:03Z",
                "execution_attempt_ref": command.execution_attempt_ref,
                "failure_code": command.failure_code,
                "failure_message": command.failure_message,
                "replayed": False,
                "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
            }
        )


class _LaneService:
    """Represent one lane running beside continual Attempt recovery."""

    def __init__(
        self,
        identity: AnalysisImplementationIdentity,
        run: Callable[..., Awaitable[int]],
    ) -> None:
        self.identity = identity
        self.run = run


class DisposableProviderRecoveryScenarios(
    unittest.IsolatedAsyncioTestCase
):
    async def test_recovery_claim_excludes_lane_until_failure_finishes(
        self,
    ) -> None:
        configured = _process_fixture._process_plan(drain_timeout=330)
        identity = configured.lanes[0].implementation.identity
        candidate = _attempt(
            _CURRENT_KEY,
            execution_attempt_ref="execution_attempt:sha256:" + "e" * 64,
            job_ref="job:claimed-by-recovery",
            analysis_kind_ref=identity.analysis_kind_ref,
        )
        events: list[str] = []
        client = _MutableAttemptAPI(events)
        client.attempts[_CURRENT_KEY] = candidate
        client.read_gate = asyncio.Event()
        client.fail_gate = asyncio.Event()
        stop_event = asyncio.Event()

        async def run_lane(
            *_args: object,
            attempt_ownership: object,
            **_kwargs: object,
        ) -> int:
            await _wait_until(lambda: f"read:{_CURRENT_KEY}" in events)
            self.assertFalse(attempt_ownership.claim(_CURRENT_KEY))
            client.read_gate.set()
            await client.fail_started.wait()
            self.assertFalse(attempt_ownership.claim(_CURRENT_KEY))
            client.fail_gate.set()

            claimed = False

            def claim_after_recovery() -> bool:
                nonlocal claimed
                claimed = attempt_ownership.claim(_CURRENT_KEY)
                return claimed

            await _wait_until(claim_after_recovery)
            attempt_ownership.release(_CURRENT_KEY)
            stop_event.set()
            return 0

        async def pace(_interrupt: object, _interval: float) -> bool:
            await asyncio.sleep(0)
            return stop_event.is_set()

        result = await _run_lifecycle(
            configured=configured,
            client=client,
            service=_LaneService(identity, run_lane),
            stop_event=stop_event,
            pace=pace,
        )

        self.assertEqual(result, 0)
        self.assertEqual(client.failed_keys, [_CURRENT_KEY])

    async def test_replacement_cleans_late_predecessor_without_gating_work(
        self,
    ) -> None:
        configured = _process_fixture._process_plan(drain_timeout=330)
        identity = configured.lanes[0].implementation.identity
        predecessor = _attempt(
            _PREDECESSOR_KEY,
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            job_ref="job:predecessor",
            analysis_kind_ref=identity.analysis_kind_ref,
        )
        events: list[str] = []
        client = _MutableAttemptAPI(events)
        stop_event = asyncio.Event()
        lane_admitted = asyncio.Event()

        async def run_lane(*_args: object, **_kwargs: object) -> int:
            events.append("lane:admitted")
            lane_admitted.set()
            await _wait_until(lambda: _PREDECESSOR_KEY in client.failed_keys)
            stop_event.set()
            return 0

        service = _LaneService(identity, run_lane)

        def commit_after_first_scan() -> None:
            client.attempts[_PREDECESSOR_KEY] = predecessor
            events.append("predecessor:committed")

        async def pace(_interrupt: object, _interval: float) -> bool:
            if client.inventory_reads == 1 and not client.attempts:
                await lane_admitted.wait()
                commit_after_first_scan()
            await asyncio.sleep(0)
            return stop_event.is_set()

        result = await _run_lifecycle(
            configured=configured,
            client=client,
            service=service,
            stop_event=stop_event,
            pace=pace,
        )

        self.assertEqual(result, 0)
        self.assertLess(
            events.index("lane:admitted"),
            events.index("predecessor:committed"),
        )
        self.assertLess(
            events.index("predecessor:committed"),
            events.index(f"fail:{_PREDECESSOR_KEY}"),
        )

    async def test_inventory_outage_does_not_gate_normal_work(self) -> None:
        configured = _process_fixture._process_plan(drain_timeout=330)
        identity = configured.lanes[0].implementation.identity
        events: list[str] = []
        client = _MutableAttemptAPI(events)
        client.inventory_script = [
            ExecutionAttemptInventoryUnavailable(),
            ExecutionAttemptInventoryPage(attempts=(), next_cursor=None),
        ]
        stop_event = asyncio.Event()

        async def run_lane(*_args: object, **_kwargs: object) -> int:
            events.append("lane:admitted")
            await _wait_until(lambda: client.inventory_reads >= 2)
            stop_event.set()
            return 0

        async def pace(_interrupt: object, _interval: float) -> bool:
            await asyncio.sleep(0)
            return stop_event.is_set()

        result = await _run_lifecycle(
            configured=configured,
            client=client,
            service=_LaneService(identity, run_lane),
            stop_event=stop_event,
            pace=pace,
        )

        self.assertEqual(result, 0)
        self.assertLess(events.index("lane:admitted"), events.index("inventory", 1))
        self.assertEqual(client.failed_keys, [])

    async def test_recovery_takes_over_an_attempt_after_start_commit_is_unresolved(
        self,
    ) -> None:
        async def unresolved_start(_callbacks: dict[str, object]) -> object:
            return StartCommitUnresolved()

        await self._assert_selected_job_releases_attempt_to_recovery(
            unresolved_start
        )

    async def test_uncertain_terminal_delivery_is_closed_by_continual_recovery(
        self,
    ) -> None:
        configured = _process_fixture._process_plan(drain_timeout=330)
        lane = _running_lane(configured)
        selection = _selected_job(lane.identity.analysis_kind_ref)
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection,
            lane.authority,
        )
        delivery_uncertainty = CompleteDeliveryUncertainty(
            reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref="execution_attempt:sha256:" + "d" * 64,
            terminal_command_sha256="sha256:" + "e" * 64,
        )

        async def uncertain_terminal_delivery(
            callbacks: dict[str, object],
        ) -> object:
            wait = callbacks["wait_before_terminal_redelivery"]
            if not callable(wait):
                raise AssertionError("redelivery wait is not callable")
            self.assertTrue(await wait())
            return delivery_uncertainty

        status_projections = (
            await self._assert_selected_job_releases_attempt_to_recovery(
                uncertain_terminal_delivery
            )
        )

        self.assertEqual(
            status_projections,
            ["unready:terminal_redelivery", "ready"],
        )

    async def _assert_selected_job_releases_attempt_to_recovery(
        self,
        run_one_script: Callable[[dict[str, object]], Awaitable[object]],
    ) -> list[str]:
        configured = _process_fixture._process_plan(drain_timeout=330)
        identity = configured.lanes[0].implementation.identity
        lane = _running_lane(configured)
        selection = _selected_job(identity.analysis_kind_ref)
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection,
            lane.authority,
        )
        current = _attempt(
            provider_attempt_key,
            execution_attempt_ref="execution_attempt:sha256:" + "d" * 64,
            job_ref="job:current",
            analysis_kind_ref=identity.analysis_kind_ref,
        )
        events: list[str] = []
        status_projections: list[str] = []
        client = _MutableAttemptAPI(events)
        stop_event = asyncio.Event()

        def record_status_projection(_path: Path, status: str) -> None:
            status_projections.append(status)

        async def run_lane(
            pace: ProviderPace,
            *,
            credential: object,
            provider_client: object,
            status_board: ProviderStatusBoard,
            forced_shutdown: asyncio.Event,
            attempt_ownership: object,
        ) -> int:
            del credential

            status_board.set_processor_ready(
                identity.implementation_ref,
                True,
            )
            status_board.set_feed_available(
                identity.implementation_ref,
                True,
            )

            async def selected_job_outcome(
                *_args: object,
                **arguments: object,
            ) -> object:
                outcome = await run_one_script(arguments)
                client.attempts[provider_attempt_key] = current
                await _wait_until(
                    lambda: f"inventory:{provider_attempt_key}" in events,
                )
                first_candidate_inventory = client.inventory_reads
                await _wait_until(
                    lambda: client.inventory_reads
                    > first_candidate_inventory,
                )
                self.assertNotIn(f"read:{provider_attempt_key}", events)
                self.assertEqual(client.failed_keys, [])
                return outcome

            with patch(
                "magnet_provider.controller.run_one",
                side_effect=selected_job_outcome,
            ), patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=record_status_projection,
            ):
                disposition = await _controller.run_selected_job(
                    selection,
                    lane=lane,
                    provider_client=provider_client,
                    status_board=status_board,
                    forced_shutdown=forced_shutdown,
                    pace=pace,
                    attempt_ownership=attempt_ownership,
                )

            self.assertIs(
                disposition,
                _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
            )
            await _wait_until(
                lambda: provider_attempt_key in client.failed_keys
            )
            stop_event.set()
            return 0

        async def pace(_interrupt: object, _interval: float) -> bool:
            await asyncio.sleep(0)
            return stop_event.is_set()

        result = await _run_lifecycle(
            configured=configured,
            client=client,
            service=_LaneService(identity, run_lane),
            stop_event=stop_event,
            pace=pace,
        )

        self.assertEqual(result, 0)
        self.assertEqual(client.failed_keys, [provider_attempt_key])
        return status_projections


async def _run_lifecycle(
    *,
    configured: ConfiguredProvider,
    client: _MutableAttemptAPI,
    service: _LaneService,
    stop_event: asyncio.Event,
    pace: ProviderPace,
) -> int:
    """Bound one process scenario so broken composition cannot strand tests."""

    forced_shutdown = asyncio.Event()
    with tempfile.TemporaryDirectory() as temporary:
        status_board = ProviderStatusBoard(
            Path(temporary) / "status",
            (service.identity.implementation_ref,),
            stop_event,
        )
        return await asyncio.wait_for(
            _run_provider_lifecycle(
                pace,
                configured=configured,
                credential=_process_fixture._signing_credential(),
                provider_client=client,
                services=(service,),
                status_board=status_board,
                forced_shutdown=forced_shutdown,
            ),
            timeout=_SCENARIO_TIMEOUT_SECONDS,
        )


async def _wait_until(predicate: Callable[[], bool]) -> None:
    deadline = asyncio.get_running_loop().time() + _OBSERVATION_TIMEOUT_SECONDS
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("scenario did not reach its expected state")
