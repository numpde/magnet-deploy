"""Prove the selected-Job owner exposes only feed-level dispositions."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import magnet_provider.controller as _controller
from magnet_provider.provider_attempt_recovery import ProviderAttemptOwnership
import magnet_provider.run_outcome as _run_outcome


class SelectedJobDispositionTests(unittest.IsolatedAsyncioTestCase):
    async def test_internal_continue_fact_projects_to_current_traversal(self) -> None:
        self.assertIs(
            await self._project(None),
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )

    async def test_selected_job_server_a_outage_requires_fresh_traversal(self) -> None:
        for action in (
            _run_outcome.InputReadUnavailable(),
            _run_outcome.StartNotDelivered(),
        ):
            with self.subTest(action=type(action).__name__):
                self.assertIs(
                    await self._project(action),
                    _controller.SelectedJobDisposition.START_FRESH_TRAVERSAL,
                )

    async def test_native_exit_codes_project_without_attempt_detail(self) -> None:
        self.assertIs(
            await self._project(0),
            _controller.SelectedJobDisposition.EXIT_SUCCESS,
        )
        self.assertIs(
            await self._project(1),
            _controller.SelectedJobDisposition.EXIT_FAILURE,
        )

    async def test_unexpected_internal_action_is_not_exported(self) -> None:
        with self.assertRaises(_run_outcome.FatalRunError) as raised:
            await self._project(object())
        self.assertEqual(raised.exception.reason, "selected_job_disposition")

    async def _project(self, action: object) -> _controller.SelectedJobDisposition:
        selected_job = AsyncMock(return_value=action)
        with patch(
            "magnet_provider.controller._run_selected_job",
            selected_job,
        ):
            disposition = await _controller.run_selected_job(
                object(),
                lane=object(),
                provider_client=object(),
                status_board=object(),
                forced_shutdown=asyncio.Event(),
                pace=object(),
                attempt_ownership=ProviderAttemptOwnership(),
            )
        selected_job.assert_awaited_once()
        return disposition


if __name__ == "__main__":
    unittest.main()
