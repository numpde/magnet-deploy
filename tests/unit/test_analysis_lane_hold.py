from __future__ import annotations

import asyncio
from dataclasses import fields
from unittest.mock import AsyncMock, Mock, patch
import unittest

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
import magnet_provider.analysis_lane_hold as lane_hold
from magnet_provider.job_feed import JobFeedPageBudgetReached
from magnet_provider.provider_event_logging import ProviderEventLogging
import magnet_provider.provider_events as _events
from magnet_provider.provider_status import ProviderHoldStatus



_IDENTITY = AnalysisImplementationIdentity("fixture", "fixture_analysis")


def _fields(event: object) -> dict[str, object]:
    return {field.name: getattr(event, field.name) for field in fields(event)}


class _Status:
    def __init__(self, *, stopped: bool = False) -> None:
        self.stop_event = asyncio.Event()
        if stopped:
            self.stop_event.set()
        self.calls: list[tuple[str, object]] = []

    def set_hold(self, *, implementation_ref: str, status: ProviderHoldStatus) -> None:
        self.calls.append(("status", (implementation_ref, status)))
        self.stop_event.set()


class AnalysisLaneHoldTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.event_logging = ProviderEventLogging.load()

    def test_feed_budget_hold_preserves_its_observation(self) -> None:
        cases = (
            (
                JobFeedPageBudgetReached(has_provider_execution_attempt=True),
                _events.FeedCapacityReached,
                ProviderHoldStatus.FEED_CAPACITY,
                {"has_provider_execution_attempt": True},
            ),
            (
                JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                _events.FeedCapacityReached,
                ProviderHoldStatus.FEED_CAPACITY,
                {"has_provider_execution_attempt": False},
            ),
        )
        for outcome, event_type, status, expected in cases:
            with self.subTest(event_type=event_type):
                with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
                    self.assertIs(
                        lane_hold.report_analysis_lane_hold(
                            outcome,
                            identity=_IDENTITY,
                            event_logging=self.event_logging,
                        ),
                        status,
                    )
                event = emit.call_args.args[1]
                self.assertIs(type(event), event_type)
                self.assertEqual(_fields(event), expected)


    def test_foreign_hold_outcomes_fail_before_emission(self) -> None:
        class Lookalike:
            pass

        class Derived(JobFeedPageBudgetReached):
            pass

        invalid_outcomes = (Lookalike(), object(), Derived(has_provider_execution_attempt=False))
        for outcome in invalid_outcomes:
            with self.subTest(outcome=type(outcome).__name__), patch.object(
                ProviderEventLogging,
                "emit",
                autospec=True,
            ) as emit, self.assertRaisesRegex(
                TypeError,
                "feed page limit",
            ):
                lane_hold.report_analysis_lane_hold(
                    outcome,  # type: ignore[arg-type]
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
            emit.assert_not_called()

    async def test_blocking_hold_orders_event_status_and_wait(self) -> None:
        status = _Status()
        order: list[str] = []
        with patch.object(
            ProviderEventLogging,
            "emit",
            autospec=True,
            side_effect=lambda *_args: order.append("event"),
        ):
            original_set_hold = status.set_hold

            def set_hold(*, implementation_ref: str, status: ProviderHoldStatus) -> None:
                order.append("status")
                original_set_hold(implementation_ref=implementation_ref, status=status)

            status.set_hold = set_hold  # type: ignore[method-assign]
            self.assertEqual(
                await lane_hold.hold_analysis_lane(
                    status,
                    JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                ),
                1,
            )
        self.assertEqual(order, ["event", "status"])
        self.assertEqual(status.calls[0][1][1], ProviderHoldStatus.FEED_CAPACITY)

    async def test_blocking_hold_validates_before_effects_and_preserves_failures(self) -> None:
        malformed_status = object()
        with patch.object(ProviderEventLogging, "emit", autospec=True) as emit:
            with self.assertRaises(TypeError):
                await lane_hold.hold_analysis_lane(
                    malformed_status,
                    JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        emit.assert_not_called()

        status = _Status()
        with patch.object(
            ProviderEventLogging, "emit", side_effect=RuntimeError("event")
        ) as emit:
            with self.assertRaises(RuntimeError):
                await lane_hold.hold_analysis_lane(
                    status,
                    JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        emit.assert_called_once()
        self.assertEqual(status.calls, [])

        status = _Status()
        status.set_hold = Mock(side_effect=RuntimeError("status"))  # type: ignore[method-assign]
        with patch.object(ProviderEventLogging, "emit", autospec=True), patch.object(
            status.stop_event, "wait", new_callable=AsyncMock
        ) as wait:
            with self.assertRaises(RuntimeError):
                await lane_hold.hold_analysis_lane(
                    status,
                    JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                )
        wait.assert_not_awaited()

    async def test_blocking_hold_accepts_set_stop_and_cancellation_propagates(self) -> None:
        stopped = _Status(stopped=True)
        with patch.object(ProviderEventLogging, "emit", autospec=True):
            self.assertEqual(
                await lane_hold.hold_analysis_lane(
                    stopped,
                    JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                    identity=_IDENTITY,
                    event_logging=self.event_logging,
                ),
                1,
            )

        status = _Status()
        board = status

        def hold(*, implementation_ref: str, status: ProviderHoldStatus) -> None:
            board.calls.append(("status", (implementation_ref, status)))

        status.set_hold = hold  # type: ignore[method-assign]
        task = asyncio.create_task(
            lane_hold.hold_analysis_lane(
                status,
                JobFeedPageBudgetReached(has_provider_execution_attempt=False),
                identity=_IDENTITY,
                event_logging=self.event_logging,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
