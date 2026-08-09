from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch
import unittest

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane_control import (
    SelectedJobControl,
    TerminalRetryCutoff,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_pacing import ProviderPacingError
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_status import StatusPublishError
from magnet_provider.terminal_intent import TerminalIntentUnavailable
from magnet_provider.run_generation import CreatedAtWindow


class _Status:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def set_attempt_observation_available(
        self, implementation_ref: str, available: bool
    ) -> None:
        self.calls.append(("attempt", (implementation_ref, available)))

    def set_analysis_available(self, implementation_ref: str, available: bool) -> None:
        self.calls.append(("analysis", (implementation_ref, available)))

    def set_terminal_redelivery(self, implementation_ref: str, active: bool) -> None:
        self.calls.append(("terminal", (implementation_ref, active)))


def _policy(**changes: object) -> AnalysisLanePolicy:
    values = {
        "generation_id": "test-generation",
        "generation_scope": CreatedAtWindow(datetime(2026, 1, 1, tzinfo=UTC)),
        "feed_page_size": 50,
        "feed_maximum_pages": 2,
        "operational_poll_interval_seconds": 5,
        "maximum_cancellation_observation_gap_seconds": 45,
        "analysis_unavailable_initial_retry_interval_seconds": 5,
        "analysis_unavailable_maximum_retry_interval_seconds": 12,
        **changes,
    }
    return AnalysisLanePolicy(**values)


class AnalysisLaneControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.identity = AnalysisImplementationIdentity("fixture", "fixture_analysis")
        self.status = _Status()
        self.pace = AsyncMock(return_value=False)
        self.event_logging = ProviderEventLogging.load()

    def control(self, **changes: object) -> SelectedJobControl:
        values = {
            "identity": self.identity,
            "event_logging": self.event_logging,
            "status_board": self.status,
            "policy": _policy(),
            "pace": self.pace,
            **changes,
        }
        return SelectedJobControl(**values)

    def test_constructor_validates_and_retains_exact_objects_without_effects(self) -> None:
        identity = self.identity
        event_logging = self.event_logging
        status_board = self.status
        policy = _policy()
        pace = self.pace
        control = SelectedJobControl(
            identity=identity,
            event_logging=event_logging,
            status_board=status_board,
            policy=policy,
            pace=pace,
        )
        self.assertIs(control.identity, identity)
        self.assertIs(control.event_logging, event_logging)
        self.assertIs(control.status_board, status_board)
        self.assertIs(control.policy, policy)
        self.assertIs(control.pace, pace)
        self.assertIsNone(control.operation_control_error)
        self.assertIsNone(control.terminal_retry_error)
        self.assertEqual(self.status.calls, [])
        self.pace.assert_not_awaited()
        with self.assertRaises(TypeError):
            SelectedJobControl(
                self.identity,
                self.event_logging,
                self.status,
                policy,
                self.pace,
            )
        self.assertNotEqual(control, self.control())
        representation = repr(control)
        for injected in (event_logging, status_board, policy, pace):
            self.assertNotIn(repr(injected), representation)
        self.assertNotIn("operation_control_error", representation)
        self.assertNotIn("terminal_retry_error", representation)
        self.assertNotIn("analysis_retry_count", representation)
        with self.assertRaises(AttributeError):
            control.operation_control_error = RuntimeError("no")  # type: ignore[misc]
        for field, value in (
            ("identity", object()),
            ("event_logging", object()),
            ("status_board", object()),
            ("policy", object()),
            ("pace", object()),
        ):
            with self.subTest(field=field), self.assertRaises((TypeError, RuntimeError)):
                self.control(**{field: value})

    async def test_attempt_observation_availability_events_status_and_failures(self) -> None:
        with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
            control = self.control()
            self.assertTrue(await control.report_attempt_observation_availability(False))
            self.assertTrue(await control.report_attempt_observation_availability(False))
            self.assertTrue(await control.report_attempt_observation_availability(True))
        self.assertEqual([type(call.args[1]) for call in emit.call_args_list], [
            _events.AttemptObservationUnavailable,
            _events.AttemptObservationRecovered,
        ])
        self.assertEqual(
            [name for name, _ in self.status.calls], ["attempt", "attempt", "attempt"]
        )
        with patch.object(ProviderEventLogging, "emit", side_effect=RuntimeError("event")):
            failing = self.control()
            self.assertFalse(await failing.report_attempt_observation_availability(False))
        self.assertIsNotNone(failing.operation_control_error)

        status_failure = self.control()
        with patch.object(
            status_failure.status_board,
            "set_attempt_observation_available",
            side_effect=StatusPublishError,
        ):
            self.assertFalse(
                await status_failure.report_attempt_observation_availability(False)
            )
        first_error = status_failure.operation_control_error
        with patch.object(
            ProviderEventLogging, "emit", side_effect=RuntimeError("later")
        ):
            self.assertFalse(
                await status_failure.report_attempt_observation_availability(True)
            )
        self.assertIs(status_failure.operation_control_error, first_error)

        malformed = self.control()
        self.assertFalse(await malformed.report_attempt_observation_availability(1))  # type: ignore[arg-type]
        self.assertIsInstance(malformed.operation_control_error, TypeError)

    async def test_analysis_availability_preserves_recovery_failure_as_true(self) -> None:
        with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
            control = self.control()
            self.assertTrue(await control.report_analysis_availability(False))
            self.assertTrue(await control.report_analysis_availability(False))
            for _ in range(3):
                self.assertTrue(await control.wait_before_analysis_retry())
            self.assertTrue(await control.report_analysis_availability(True))
        self.assertEqual(
            [type(call.args[1]) for call in emit.call_args_list],
            [_events.AnalysisUnavailable, _events.AnalysisRecovered],
        )
        recovered = self.control()
        with patch.object(
            recovered.status_board,
            "set_analysis_available",
            side_effect=StatusPublishError,
        ):
            self.assertFalse(await recovered.report_analysis_availability(False))
            self.assertTrue(await recovered.report_analysis_availability(True))
        self.assertIsNotNone(recovered.operation_control_error)

        cancelled = self.control()
        with patch.object(
            ProviderEventLogging, "emit", side_effect=asyncio.CancelledError()
        ):
            with self.assertRaises(asyncio.CancelledError):
                await cancelled.report_analysis_availability(False)
        self.assertIsNone(cancelled.operation_control_error)

    async def test_retry_pacing_doubles_clamps_and_retains_failures(self) -> None:
        control = self.control()
        self.assertTrue(await control.wait_before_analysis_retry())
        self.assertTrue(await control.wait_before_analysis_retry())
        self.assertTrue(await control.wait_before_analysis_retry())
        self.assertEqual(
            [call.args for call in self.pace.await_args_list],
            [(None, 5.0), (None, 10.0), (None, 12.0)],
        )
        self.pace.reset_mock()
        self.assertTrue(await control.wait_before_attempt_observation())
        self.pace.assert_awaited_once_with(None, 5.0)

        failure = self.control(pace=AsyncMock(side_effect=RuntimeError("pace")))
        self.assertFalse(await failure.wait_before_analysis_retry())
        self.assertIsNotNone(failure.operation_control_error)
        pacing_failure = self.control(
            pace=AsyncMock(side_effect=ProviderPacingError("invalid_result"))
        )
        self.assertFalse(await pacing_failure.wait_before_analysis_retry())
        self.assertIsInstance(pacing_failure.operation_control_error, ProviderPacingError)
        stops = self.control(pace=AsyncMock(return_value=True))
        self.assertFalse(await stops.wait_before_analysis_retry())
        cancelled = self.control(pace=AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await cancelled.wait_before_attempt_observation()
        self.assertIsNone(cancelled.operation_control_error)

    async def test_start_redelivery_uses_delay_only_pacing_and_retains_failure(
        self,
    ) -> None:
        control = self.control()
        self.assertTrue(await control.wait_before_start_redelivery())
        self.pace.assert_awaited_once_with(None, 5.0)

        failure = self.control(pace=AsyncMock(side_effect=RuntimeError("pace")))
        self.assertFalse(await failure.wait_before_start_redelivery())
        self.assertIsInstance(failure.operation_control_error, RuntimeError)

        cancelled = self.control(
            pace=AsyncMock(side_effect=asyncio.CancelledError())
        )
        with self.assertRaises(asyncio.CancelledError):
            await cancelled.wait_before_start_redelivery()
        self.assertIsNone(cancelled.operation_control_error)

    async def test_terminal_retry_events_deduplicate_and_preserve_cutoff(self) -> None:
        unavailable = TerminalIntentUnavailable(operation="load", reason="busy")
        with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
            control = self.control()
            self.assertTrue(await control.wait_before_terminal_retention_retry(unavailable))
            self.assertTrue(await control.wait_before_terminal_retention_retry(unavailable))
            self.assertTrue(await control.wait_before_terminal_retirement_retry(unavailable))
            self.assertTrue(await control.wait_before_terminal_redelivery())
        self.assertEqual(
            [type(call.args[1]) for call in emit.call_args_list],
            [
                _events.TerminalRetentionUnavailable,
                _events.TerminalRetirementUnavailable,
                _events.TerminalDeliveryUnavailable,
            ],
        )
        self.assertEqual([name for name, _ in control.status_board.calls], ["terminal"])

        cutoff = self.control(pace=AsyncMock(return_value=True))
        with self.assertRaises(TerminalRetryCutoff):
            await cutoff.wait_before_terminal_redelivery()
        self.assertIsNone(cutoff.terminal_retry_error)
        malformed = self.control()
        self.assertFalse(await malformed.wait_before_terminal_retention_retry(object()))  # type: ignore[arg-type]
        self.assertIsInstance(malformed.terminal_retry_error, TypeError)
        replacement = self.control(
            pace=AsyncMock(side_effect=[RuntimeError("first"), RuntimeError("second")])
        )
        self.assertFalse(await replacement.wait_before_terminal_retention_retry(unavailable))
        first = replacement.terminal_retry_error
        self.assertFalse(await replacement.wait_before_terminal_retention_retry(unavailable))
        self.assertIsNot(replacement.terminal_retry_error, first)
