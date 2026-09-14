"""Specify continual Attempt recovery beside disposable-provider work.

Inventory outages and an initially empty inventory do not gate lane admission.
The live process protects its own Attempt only for the duration of its claim.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import tempfile
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch, AsyncMock

import magnet_provider.controller as _controller
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane import RunningAnalysisLane
from magnet_provider.attempt_outcome import (
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    PreparedAttemptFail,
    restore_attempt_complete,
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
from magnet_provider.terminal_outbox import TerminalOutbox, TerminalOutboxError, DurableTerminalClient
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
    terminal_outbox: TerminalOutbox | None = None,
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
                terminal_outbox=terminal_outbox,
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


class TerminalReportProcessLossScenarios(unittest.IsolatedAsyncioTestCase):
    async def test_completed_result_survives_reporting_process_loss(self) -> None:
        # The child owns the only prepared result. Its stdout is API-side test
        # evidence, never a journal or command injected into replacement recovery.
        state_directory = tempfile.TemporaryDirectory()
        self.addCleanup(state_directory.cleanup)
        outbox_path = Path(state_directory.name) / "terminal"
        child = subprocess.run(
            [sys.executable, "-c", textwrap.dedent("""
                import asyncio, os, sys
                from pathlib import Path
                from magnet_provider.terminal_outbox import TerminalOutbox, TerminalOutboxError, DurableTerminalClient
                from magnet_provider.attempt_outcome import prepare_attempt_complete
                from magnet_provider.provider_event_logging import ProviderEventLogging
                from magnet_provider.provider_protocol import ExecutionAttemptUnavailable, ExecutionAttemptCommitCertainty
                from magnet_provider.terminal_delivery import deliver_terminal_command
                class API:
                    async def complete_attempt(self, command):
                        print(command.canonical_body.hex(), flush=True)
                        return ExecutionAttemptUnavailable(ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE)
                    async def fail_attempt(self, command):
                        raise AssertionError("completion must not turn into failure")
                async def process_lost():
                    os._exit(73)
                command = prepare_attempt_complete(
                    execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
                    result_schema_id="test.provider.analysis_result.v1",
                    canonical_result=b'{"result":"completed-once"}',
                )
                asyncio.run(deliver_terminal_command(
                    command, event_logging=ProviderEventLogging.load(),
                    provider_attempt_key="magnet-provider.v1:" + "a" * 64,
                    provider_client=DurableTerminalClient(API(), TerminalOutbox(Path(sys.argv[1]), binding="test-provider")), wait_before_redelivery=process_lost,
                ))
            """), str(outbox_path)], capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(child.returncode, 73, child.stderr)
        sent_body = bytes.fromhex(child.stdout.strip())
        self.assertEqual(restore_attempt_complete(sent_body).canonical_result,
                         b'{"result":"completed-once"}')

        configured = _process_fixture._process_plan(drain_timeout=330)
        identity = configured.lanes[0].implementation.identity
        completed_bodies: list[bytes] = []
        stop_event = asyncio.Event()

        class ReplacementAPI(_MutableAttemptAPI):
            async def complete_attempt(self, command):
                completed_bodies.append(command.canonical_body)
                stop_event.set()
                fingerprint = "sha256:" + sha256(command.canonical_result).hexdigest()
                result_ref = "analysis_result:sha256:" + sha256(canonical_json_bytes({
                    "execution_attempt_ref": command.execution_attempt_ref,
                    "result_fingerprint": fingerprint,
                    "result_schema_id": command.result_schema_id,
                })).hexdigest()
                return canonical_json_bytes({
                    "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
                    "execution_attempt_ref": command.execution_attempt_ref,
                    "analysis_result_ref": result_ref,
                    "result_fingerprint": fingerprint,
                    "result_schema_id": command.result_schema_id,
                    "result_byte_length": len(command.canonical_result),
                    "committed_at": "2026-09-14T12:00:00Z",
                    "replayed": False,
                })

        client = ReplacementAPI([])
        client.attempts[_PREDECESSOR_KEY] = _attempt(
            _PREDECESSOR_KEY,
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            job_ref="job:completed-before-process-loss",
            analysis_kind_ref=identity.analysis_kind_ref,
        )

        async def lane(*_args, **_kwargs):
            # Recovery must not invoke a model to recreate the lost result.
            await _wait_until(lambda: bool(client.failed_keys or completed_bodies))
            stop_event.set()
            return 0

        async def pace(_interrupt, _interval):
            await asyncio.sleep(0)
            return stop_event.is_set()

        outbox = TerminalOutbox(outbox_path, binding="test-provider")
        self.addCleanup(outbox.close)
        result = await _run_lifecycle(
            configured=configured, client=client,
            service=_LaneService(identity, lane), stop_event=stop_event, pace=pace,
            terminal_outbox=outbox,
        )
        self.assertEqual(result, 0)
        with self.subTest("no fabricated interruption failure"):
            self.assertEqual(client.failed_keys, [],
                             "A reporting outage must not replace completed work with an interruption failure")
        with self.subTest("exact completion retained across process loss"):
            self.assertEqual(completed_bodies, [sent_body])


    async def test_full_outbox_stops_before_start_or_computation(self):
        from magnet_provider.attempt_outcome import prepare_attempt_fail
        from magnet_provider.provider_attempt_recovery import ProviderAttemptOwnership
        with tempfile.TemporaryDirectory() as directory:
            store = TerminalOutbox(Path(directory) / "terminal", binding="capacity-proof")
            self.addCleanup(store.close)
            for index in range(64):
                store.retain("magnet-provider.v1:" + format(index, "064x"), prepare_attempt_fail(
                    execution_attempt_ref="execution_attempt:sha256:" + format(index, "064x"),
                    failure_code="provider_interrupted", failure_message="Interrupted synthetic fixture work.",
                ))
            configured = _process_fixture._process_plan(drain_timeout=330)
            lane = _running_lane(configured)
            stop_event = asyncio.Event()
            status = ProviderStatusBoard(Path(directory) / "status", (lane.identity.implementation_ref,), stop_event)
            client = DurableTerminalClient(_MutableAttemptAPI([]), store)
            async def pace(_interrupt, _interval):
                return False
            with patch.object(_controller, "run_one", new=AsyncMock(side_effect=AssertionError("new work entered before capacity admission"))) as run:
                with self.assertRaises(TerminalOutboxError):
                    await _controller.run_selected_job(
                        _selected_job(lane.identity.analysis_kind_ref), lane=lane,
                        provider_client=client, status_board=status, forced_shutdown=asyncio.Event(),
                        pace=pace, attempt_ownership=ProviderAttemptOwnership(retained=store.retains),
                    )
                run.assert_not_awaited()

    async def test_unconfirmed_startup_delivery_never_admits_lanes(self):
        from magnet_provider.attempt_outcome import prepare_attempt_complete
        from magnet_provider.provider_event_logging import ProviderEventLogging
        from magnet_provider.provider_events import render_provider_event
        from magnet_provider.provider_protocol import ExecutionAttemptUnavailable, ExecutionAttemptCommitCertainty
        for stopping in (False, True):
            with self.subTest(stopping=stopping), tempfile.TemporaryDirectory() as directory:
                store = TerminalOutbox(Path(directory) / "terminal", binding="startup-proof")
                self.addCleanup(store.close)
                command = prepare_attempt_complete(
                    execution_attempt_ref="execution_attempt:sha256:" + "d" * 64,
                    result_schema_id="test.provider.analysis_result.v1",
                    canonical_result=b'{"result":"retained"}',
                )
                store.retain(_PREDECESSOR_KEY, command)
                configured = _process_fixture._process_plan(drain_timeout=330)
                identity = configured.lanes[0].implementation.identity
                stop_event = asyncio.Event()
                admitted = []
                messages = []
                class UnavailableAPI(_MutableAttemptAPI):
                    async def complete_attempt(self, command):
                        return ExecutionAttemptUnavailable(ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE)
                async def pace(_interrupt, _interval):
                    if stopping:
                        stop_event.set()
                    return True
                async def lane(*_args, **_kwargs):
                    admitted.append(True)
                    stop_event.set()
                    return 0
                emit_original = ProviderEventLogging.emit
                def record_event(owner, event):
                    messages.append(render_provider_event(event))
                    return emit_original(owner, event)
                with patch.object(ProviderEventLogging, "emit", autospec=True,
                                  side_effect=record_event):
                    result = await _run_lifecycle(
                        configured=configured, client=UnavailableAPI([]),
                        service=_LaneService(identity, lane), stop_event=stop_event,
                        pace=pace, terminal_outbox=store,
                    )
                with self.subTest(check="exit disposition"):
                    self.assertEqual(result, 0 if stopping else 1)
                with self.subTest(check="no admission"):
                    self.assertEqual(admitted, [])
                with self.subTest(check="retention explanation"):
                    self.assertTrue(any("retained" in message and "does not confirm user delivery" in message for message in messages))
                    self.assertFalse(any("recovered" in message for message in messages))
                    retained = [message for message in messages if "Startup terminal recovery stopped" in message]
                    self.assertEqual(len(retained), 1)
                    self.assertIn("Automatic retries are stopped in this process", retained[0])
                    self.assertIn("restart resumes only the retained command's permitted recovery", retained[0])
                    self.assertIn("Provider ops must restore service access before restarting", retained[0])
                self.assertEqual(store.records()[0][1].canonical_body, command.canonical_body)
