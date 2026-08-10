"""Specify cross-process safety after an ambiguous Attempt start."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    InProgressExecutionAttempt,
)
from magnet_provider.provider_process import _run_provider_lifecycle
from magnet_provider.provider_status import ProviderStatusBoard

import test_provider_process as _process_fixture


class _LateCommittingStartClient(_process_fixture._TrackedProviderClient):
    """Model Server A committing a predecessor start after an empty read."""

    def __init__(self, events: list[str], *, analysis_kind_ref: str) -> None:
        super().__init__(events)
        self._analysis_kind_ref = analysis_kind_ref
        self._committed_attempt: InProgressExecutionAttempt | None = None
        self.predecessor_committed = asyncio.Event()
        self.predecessor_resolved = asyncio.Event()

    async def read_execution_attempt_inventory_page(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> ExecutionAttemptInventoryPage:
        if (limit, cursor) != (1, None):
            raise AssertionError("startup inventory query changed")
        attempts = (
            ()
            if self._committed_attempt is None
            else (self._committed_attempt,)
        )
        if not attempts:
            self._events.append("inventory:empty")
            asyncio.get_running_loop().call_soon(self._commit_predecessor_start)
        return ExecutionAttemptInventoryPage(
            attempts=attempts,
            next_cursor=None,
        )

    def _commit_predecessor_start(self) -> None:
        self._committed_attempt = InProgressExecutionAttempt(
            analysis_kind_ref=self._analysis_kind_ref,
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            job_ref="job:predecessor",
            provider_attempt_key="magnet-provider.v1:" + "a" * 64,
            started_at=datetime(2026, 8, 10, tzinfo=UTC),
        )
        self._events.append("predecessor:committed")
        self.predecessor_committed.set()


class UncertainStartRestartScenarioTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_inventory_does_not_authorize_lanes_before_old_start_is_resolved(
        self,
    ) -> None:
        """A new process must close the predecessor start race before admission."""

        configured = _process_fixture._process_plan(drain_timeout=330)
        identity = configured.lanes[0].implementation.identity
        events: list[str] = []
        client = _LateCommittingStartClient(
            events,
            analysis_kind_ref=identity.analysis_kind_ref,
        )

        async def run_lane(*_args: object, **_kwargs: object) -> int:
            events.append("lane:admitted")
            return 1

        service = SimpleNamespace(
            identity=identity,
            recover_terminal_intent=AsyncMock(return_value=None),
            run=run_lane,
        )
        stop_event = asyncio.Event()
        forced_shutdown = asyncio.Event()
        pace = AsyncMock(return_value=False)

        with tempfile.TemporaryDirectory() as temporary:
            status_board = ProviderStatusBoard(
                Path(temporary) / "status",
                (identity.implementation_ref,),
                stop_event,
            )
            lifecycle = asyncio.create_task(
                _run_provider_lifecycle(
                    pace,
                    configured=configured,
                    credential=_process_fixture._signing_credential(),
                    provider_client=client,
                    services=(service,),
                    receipt_only_attempt_recovery_terminal_intents=(),
                    startup_cleanup_terminal_intents=(
                        _process_fixture._NoTerminalIntents()
                    ),
                    status_board=status_board,
                    forced_shutdown=forced_shutdown,
                )
            )
            try:
                await asyncio.wait_for(
                    client.predecessor_committed.wait(),
                    timeout=1,
                )
                await asyncio.sleep(0)
                self.assertEqual(
                    events[:2],
                    ["inventory:empty", "predecessor:committed"],
                )
                self.assertFalse(client.predecessor_resolved.is_set())
                self.assertNotIn(
                    "lane:admitted",
                    events,
                    "fresh lane work began while the predecessor start "
                    "remained unresolved",
                )
            finally:
                if not lifecycle.done():
                    lifecycle.cancel()
                with suppress(asyncio.CancelledError):
                    await lifecycle
