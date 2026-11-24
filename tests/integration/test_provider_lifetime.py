"""Keep the real supervisor lock through process-owned Attempt settlement.

The held ACK and retirement ports are scripted. These tests prove the process
guard's release ordering; physical native exit is qualified separately.
"""

import asyncio
import errno
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from provider_core.lifetime import ProviderLifetime

from magnet_provider.analysis_lane_service import AnalysisLaneService
from magnet_provider.provider_process import _finish_provider_lifetime

from test_live_attempt_controller import _DeliveryTransport, _Scenario


class _HeldAcknowledgement(_DeliveryTransport):
    """Retain one original exchange when its caller stops observing it."""

    def __init__(self, scenario):
        super().__init__(scenario)
        self.entered, self.interrupted = asyncio.Event(), asyncio.Event()
        self.release = asyncio.get_running_loop().create_future()

    async def exchange(self, request, *, maximum_bytes, owner):
        self.retirement_confirmed = False
        self.pending_owner = owner
        self.entered.set()
        while not self.release.done():
            try:
                await asyncio.shield(self.release)
            except asyncio.CancelledError:
                # Cancellation is deliberately not an ACK or endpoint retirement.
                self.interrupted.set()
        response = await super().exchange(request, maximum_bytes=maximum_bytes, owner=owner)
        self.retirement_confirmed = True
        self.pending_owner = None
        return response

    async def retire(self, *, owner):
        if not self.release.done():
            raise TimeoutError("The scripted original ACK exchange remains unresolved")
        await super().retire(owner=owner)


class _HeldRuntimeCleanup:
    """An explicit resource-cleanup obligation, without an OS-exit claim."""

    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.get_running_loop().create_future()
        self.final_entered = asyncio.Event()
        self.final_release = asyncio.get_running_loop().create_future()
        self.calls = 0

    async def interrupt(self):
        await self.aclose()

    async def aclose(self):
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            await asyncio.shield(self.release)
        else:
            self.final_entered.set()
            await asyncio.shield(self.final_release)


class ProviderLifetimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.original = ProviderLifetime(root).open()
        self.successor = ProviderLifetime(root)
        self.addCleanup(self.original.close)
        self.addCleanup(self.successor.close)
        self.scenario = _Scenario(self.directory.name)
        self.service = AnalysisLaneService(self.scenario.lane.configured)
        self.runtime = _HeldRuntimeCleanup()
        self.service._runtime_owner = self.runtime

    def assert_successor_excluded(self):
        with self.assertRaises(BlockingIOError) as refusal:
            self.successor.open()
        self.assertIn(refusal.exception.errno, (errno.EAGAIN, errno.EWOULDBLOCK))

    def finish(self):
        return asyncio.create_task(_finish_provider_lifetime(
            self.original, self.scenario.claims,
            ((self.service, self.scenario.intake),), None,
            {}, {},
        ))

    async def test_original_pending_ack_keeps_process_guard_until_ack_and_resource_cleanup(self):
        s = self.scenario
        transport = _HeldAcknowledgement(s)
        delivery = s.delivery()
        delivery._transport = transport
        run = finish = None
        try:
            with patch.object(s, "delivery", return_value=delivery):
                run = asyncio.create_task(s.run())
                await asyncio.wait_for(transport.entered.wait(), 2)
            controller, = s.controllers
            self.service.current_controller = controller
            self.assertFalse(controller.shutdown_ready)
            self.assert_successor_excluded()
            run.cancel()
            await asyncio.wait_for(s.status.stop_event.wait(), 2)
            self.assertFalse(run.done())
            self.assertFalse(transport.interrupted.is_set())
            self.assertIn(controller, s.claims.live_owners())
            self.assert_successor_excluded()
            transport.release.set_result(None)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(run), 5)
            self.assertTrue(controller.shutdown_ready)
            finish = self.finish()
            await asyncio.wait_for(self.runtime.entered.wait(), 5)
            self.assertFalse(finish.done())
            self.assert_successor_excluded()
            self.runtime.release.set_result(None)
            await asyncio.wait_for(finish, 5)
            self.assertTrue(controller.shutdown_ready)
            self.successor.open()
            self.assertEqual(len(transport.requests), 1)
        finally:
            if not transport.release.done():
                transport.release.set_result(None)
            if not self.runtime.release.done():
                self.runtime.release.set_result(None)
            if not self.runtime.final_release.done():
                self.runtime.final_release.set_result(None)
            if run is not None:
                await asyncio.gather(run, return_exceptions=True)
            if finish is not None:
                finish.cancel()
                await asyncio.gather(finish, return_exceptions=True)

    async def test_report_ack_cannot_unlock_while_original_session_retirement_is_unresolved(self):
        s = self.scenario
        entered = asyncio.Event()
        retirement = asyncio.get_running_loop().create_future()
        create_session = s.processor.create_session

        def with_held_retirement(**settings):
            session = create_session(**settings)
            original_retire = session.retire

            async def retire():
                entered.set()
                await asyncio.shield(retirement)
                await original_retire()

            session.retire = retire
            return session

        run = finish = None
        try:
            with patch.object(s.processor, "create_session", side_effect=with_held_retirement):
                run = asyncio.create_task(s.run())
                await asyncio.wait_for(entered.wait(), 2)
                await asyncio.wait_for(s.delivery_entered.wait(), 2)
            controller, = s.controllers
            self.service.current_controller = controller
            self.assertIn("ack:job:one", s.order)
            self.assertFalse(controller.work_settled)
            self.assertFalse(controller.shutdown_ready)
            self.assert_successor_excluded()
            run.cancel()
            await asyncio.wait_for(s.status.stop_event.wait(), 2)
            self.assertFalse(run.done())
            self.assert_successor_excluded()
            retirement.set_result(None)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(run), 5)
            self.assertTrue(controller.shutdown_ready)
            finish = self.finish()
            await asyncio.wait_for(self.runtime.entered.wait(), 5)
            self.assertFalse(finish.done())
            self.assert_successor_excluded()
            self.runtime.release.set_result(None)
            await asyncio.wait_for(finish, 5)
            self.assertTrue(controller.shutdown_ready)
            self.successor.open()
            self.assertEqual(len(s.deliveries[0]._transport.requests), 1)
        finally:
            if not retirement.done():
                retirement.set_result(None)
            if not self.runtime.release.done():
                self.runtime.release.set_result(None)
            if not self.runtime.final_release.done():
                self.runtime.final_release.set_result(None)
            if run is not None:
                await asyncio.gather(run, return_exceptions=True)
            if finish is not None:
                finish.cancel()
                await asyncio.gather(finish, return_exceptions=True)

    async def test_early_finalizer_keeps_runtime_and_guard_until_report_settles(self):
        """Pending report acknowledgement gates runtime cleanup and lock release."""
        s = self.scenario
        transport = _HeldAcknowledgement(s)
        delivery = s.delivery()
        delivery._transport = transport
        run = finish = None
        try:
            with patch.object(s, 'delivery', return_value=delivery):
                run = asyncio.create_task(s.run())
                await asyncio.wait_for(transport.entered.wait(), 2)
            controller, = s.controllers
            self.service.current_controller = controller
            joined = asyncio.Event()
            original_join = controller.join

            async def observe_join():
                joined.set()
                return await original_join()

            with patch.object(controller, "join", side_effect=observe_join):
                finish = self.finish()
                await asyncio.wait_for(joined.wait(), 5)
                self.assertFalse(controller.shutdown_ready)
                self.assertFalse(self.runtime.entered.is_set())
                self.assertFalse(finish.done())
                self.assert_successor_excluded()
                transport.release.set_result(None)
                await asyncio.wait_for(asyncio.shield(run), 5)
                await asyncio.wait_for(self.runtime.entered.wait(), 5)
                self.assertTrue(controller.shutdown_ready)
                self.assertFalse(finish.done())
                self.assert_successor_excluded()
                self.runtime.release.set_result(None)
                retained = await asyncio.wait_for(finish, 5)
                self.assertEqual(retained, ())
            self.successor.open()
        finally:
            if not transport.release.done():
                transport.release.set_result(None)
            if not self.runtime.release.done():
                self.runtime.release.set_result(None)
            if not self.runtime.final_release.done():
                self.runtime.final_release.set_result(None)
            if run is not None:
                await asyncio.gather(run, return_exceptions=True)
            if finish is not None:
                finish.cancel()
                await asyncio.gather(finish, return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
