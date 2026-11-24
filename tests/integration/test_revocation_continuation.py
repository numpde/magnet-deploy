"""The real lane must await revoked preparation cleanup before taking the next Job."""

import asyncio
from dataclasses import replace
from hashlib import sha256
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from provider_core.controller import AttemptController, ControllerFailed
from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob, JobPage
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, INPUT_SCHEMA
from provider_core.ownership import AttemptClaims, LiveAttemptLimits

from magnet_provider.analysis_lane_service import _admit_serially
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import UnexpectedInternalException
from magnet_provider.provider_status import StatusPublishError
from test_live_attempt_controller import CREATED, KIND, _Scenario, _response


class RevocationContinuationTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, reason, *, delayed):
        with TemporaryDirectory() as directory:
            claims = AttemptClaims.live(limits=LiveAttemptLimits(1, 131072, 2097152))
            scenario = _Scenario(directory, claims=claims)
            policy = replace(scenario.lane.configured.policy, operational_poll_interval_seconds=0.001)
            scenario.lane = replace(scenario.lane, configured=replace(scenario.lane.configured, policy=policy))
            processor, runtime = scenario.processor, scenario.lane.runtime_owner
            preparing = [asyncio.Event() for _ in range(3)]
            retiring = [asyncio.Event() for _ in range(3)]
            closed = [asyncio.Event() for _ in range(3)]
            for index, event in enumerate(closed):
                if not delayed or index:
                    event.set()
            selections = []
            for index in range(4):
                job, content = "job:" + str(index), b"ethanol in CDCl3"
                scenario.inputs[job] = content
                selections.append(DiscoveredJob(FeedInputFacts(job, INPUT_SCHEMA,
                    "sha256:" + sha256(content).hexdigest(), len(content)), KIND, CREATED))

            async def jobs(**_query):
                if scenario.controllers:
                    scenario.status.stop_event.set()
                    return JobPage(KIND, False, (), None)
                return JobPage(KIND, False, tuple(selections), None)

            scenario.intake.jobs = AsyncMock(side_effect=jobs)
            create_session = processor.create_session

            def revocable_session(**settings):
                self.assertEqual(claims.live_owners(), ())
                if scenario.controllers:
                    self.assertTrue(scenario.controllers[-1].shutdown_ready)
                index = len(processor.sessions)
                session = create_session(**settings)
                if index < 3:
                    prepare, retire = session.prepare, session.retire

                    async def prepare_until_revoked(*args, **kwargs):
                        await prepare(*args, **kwargs)
                        preparing[index].set()
                        await asyncio.Future()

                    async def retire_original():
                        retiring[index].set()
                        await closed[index].wait()
                        await retire()

                    session.prepare = AsyncMock(side_effect=prepare_until_revoked)
                    session.retire = AsyncMock(side_effect=retire_original)
                return session

            processor.create_session = revocable_session
            new_api = scenario.api

            def revocation_api():
                index = len(processor.sessions) - 1
                api = new_api()
                exchange = api._transport.exchange

                async def exchange_with_revocation(request, **options):
                    reply = await exchange(request, **options)
                    if request.method == "GET" and index < 3 and preparing[index].is_set():
                        return _response({"schema_id": "nmr.provider.execution_attempt_read_response.v1",
                                          "execution_attempt_ref": api._transport.attempt,
                                          "job_ref": api._transport.job,
                                          "state": "expired" if reason == "expired" else "in_progress",
                                          "job_state": "cancelled" if reason == "cancelled" else "open"})
                    return reply

                api._transport.exchange = exchange_with_revocation
                return api

            live = AttemptController.live

            def bounded_cleanup(*args, **settings):
                # Shorten the existing production policy for this failure witness;
                # controller, driver, cleanup task and continuation remain real.
                settings["task_settle_seconds"] = 0.01
                return live(*args, **settings)

            with patch("magnet_provider.provider_status._replace_status"), patch.object(
                AttemptController, "live", side_effect=bounded_cleanup,
            ):
                scenario.status.set_processor_ready("fixture", True)
                scenario.status.set_feed_available("fixture", True)
                task = asyncio.create_task(_admit_serially(
                    lane=scenario.lane, new_attempt_api=revocation_api, new_delivery_client=scenario.delivery,
                    intake_api=scenario.intake, status_board=scenario.status, forced_shutdown=scenario.forced,
                    pace=scenario.pace, claims=claims, retain_controller=scenario.controllers.append,
                ))
                try:
                    await asyncio.wait_for(retiring[0].wait(), 2)
                    if delayed:
                        with self.assertRaises(ControllerFailed):
                            await asyncio.wait_for(scenario.controllers[0].join(), 2)
                        self.assertEqual(claims.live_owners(), (scenario.controllers[0],))
                        self.assertEqual(len(scenario.controllers), 1)
                        await asyncio.wait({task}, timeout=0.05)
                        self.assertFalse(task.done(), "The lane exited while its original preparation cleanup was still owned")
                        self.assertFalse(scenario.status.stop_event.is_set())
                        closed[0].set()
                    result = await asyncio.wait_for(task, 2)
                    self.assertEqual(result, 0)
                finally:
                    for event in closed:
                        event.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    for controller in scenario.controllers:
                        if not controller.shutdown_ready:
                            try:
                                await controller.settle()
                            except ControllerFailed:
                                pass
            self.assertEqual(len(scenario.controllers), 4)
            self.assertEqual(claims.live_owners(), ())
            self.assertTrue(all(controller.shutdown_ready for controller in scenario.controllers))
            self.assertIs(scenario.processor, processor)
            self.assertIs(scenario.lane.runtime_owner, runtime)
            self.assertGreaterEqual(scenario.order.count("ready"), 5)
            self.assertEqual(scenario.order.count("execute"), 1)
            self.assertEqual([len(client._transport.requests) for client in scenario.deliveries], [0, 0, 0, 1])
            self.assertEqual(scenario.order.count("ack:job:3"), 1)
            for session in processor.sessions:
                session.prepare.assert_awaited_once()
                session.retire.assert_awaited_once()
            for controller in scenario.controllers[:3]:
                self.assertIsNotNone(controller.last_failure)
                observed = controller.last_failure.cause.cause.observation
                self.assertEqual(observed.state, "expired" if reason == "expired" else "in_progress")

    async def test_cancelled_preparation_waits_for_original_cleanup_then_continues(self):
        await self.exercise("cancelled", delayed=True)

    async def test_expired_preparation_waits_for_original_cleanup_then_continues(self):
        await self.exercise("expired", delayed=True)

    async def test_settled_cancellation_keeps_the_lane_and_worker_reusable(self):
        await self.exercise("cancelled", delayed=False)

    async def test_settled_expiry_keeps_the_lane_and_worker_reusable(self):
        await self.exercise("expired", delayed=False)

    async def test_cancelled_continuation_keeps_original_control_and_interpreter_diagnostics(self):
        with TemporaryDirectory() as directory:
            scenario = _Scenario(directory)
            policy = replace(scenario.lane.configured.policy, operational_poll_interval_seconds=0.001)
            scenario.lane = replace(scenario.lane, configured=replace(scenario.lane.configured, policy=policy))
            continuation_entered, resource_closed = asyncio.Event(), asyncio.Event()
            continuation_tasks = []
            control_failure = StatusPublishError()
            create_session = scenario.processor.create_session
            live, settle_revocation = AttemptController.live, AttemptController.settle_revocation

            def session_with_diagnostics(**settings):
                session = create_session(**settings)
                prepare, retire = session.prepare, session.retire
                session.interpreter_diagnostic_failure = OSError(5, "private fixture diagnostic")

                async def prepare_until_revoked(*args, **kwargs):
                    await settings["report_availability"](False)
                    await prepare(*args, **kwargs)
                    scenario.job_state = "cancelled"
                    await asyncio.Future()

                async def retire_original():
                    await resource_closed.wait()
                    await retire()

                session.prepare = AsyncMock(side_effect=prepare_until_revoked)
                session.retire = AsyncMock(side_effect=retire_original)
                return session

            def bounded_cleanup(*args, **settings):
                settings["task_settle_seconds"] = 0.01
                return live(*args, **settings)

            async def observe_continuation(controller, failure):
                continuation_tasks.append(asyncio.current_task())
                continuation_entered.set()
                return await settle_revocation(controller, failure)

            scenario.processor.create_session = session_with_diagnostics
            with patch("magnet_provider.provider_status._replace_status"), patch.object(
                AttemptController, "live", side_effect=bounded_cleanup,
            ), patch.object(AttemptController, "settle_revocation", new=observe_continuation), patch.object(
                type(scenario.status), "set_analysis_available", side_effect=control_failure,
            ), patch.object(ProviderEventLogging, "emit") as emitted:
                running = asyncio.create_task(scenario.run())
                try:
                    await asyncio.wait_for(continuation_entered.wait(), 2)
                    self.assertFalse(scenario.controllers[0].shutdown_ready)
                    continuation_tasks[0].cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(scenario.controllers[0].shutdown_ready)
                    resource_closed.set()
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await asyncio.wait_for(running, 2)
                    self.assertIs(caught.exception.__cause__, control_failure)
                    self.assertTrue(any(isinstance(call.args[0], UnexpectedInternalException)
                                        for call in emitted.call_args_list))
                finally:
                    resource_closed.set()
                    await asyncio.gather(running, return_exceptions=True)
            self.assertEqual(scenario.claims.live_owners(), ())
            self.assertTrue(scenario.controllers[0].shutdown_ready)
            scenario.processor.sessions[0].prepare.assert_awaited_once()
            scenario.processor.sessions[0].retire.assert_awaited_once()
            scenario.processor.sessions[0].execute.assert_not_awaited()
