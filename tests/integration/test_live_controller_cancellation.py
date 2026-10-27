"""Keep caller cancellation primary while real SDK cleanup and status failure coexist."""

import asyncio
import tempfile
import unittest
from unittest.mock import patch

from provider_core.controller import AttemptController, ControllerFailed
from provider_core.execution import AttemptExecutor, ExecutionFailed

from magnet_provider.provider_status import StatusPublishError
from test_live_attempt_controller import _Scenario


class LiveControllerCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_caller_cancellation_retains_status_and_unfinished_cleanup_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _Scenario(directory)
            scenario.release_execute.clear()
            status_failure = StatusPublishError("private status publication marker")
            cleanup_entered, release_cleanup = asyncio.Event(), asyncio.Event()
            cleanup = None
            create_session = scenario.processor.create_session
            create_controller = AttemptController.live

            def observed_session(**settings):
                session = create_session(**settings)
                prepare, retire = session.prepare, session.retire

                async def prepare_with_status(acknowledged, instructions, *, report_condition):
                    self.assertTrue(await settings["report_availability"](True))
                    return await prepare(acknowledged, instructions, report_condition=report_condition)

                async def retire_original():
                    cleanup_entered.set()
                    await release_cleanup.wait()
                    await retire()

                async def join_original_retirement():
                    nonlocal cleanup
                    if cleanup is None:
                        cleanup = asyncio.create_task(retire_original())
                    await asyncio.shield(cleanup)

                session.prepare = prepare_with_status
                session.retire = join_original_retirement
                return session

            def bounded_controller(*args, **settings):
                return create_controller(*args, **(settings | {"task_settle_seconds": 0.01}))

            with patch.object(type(scenario.status), "set_analysis_available", side_effect=status_failure), patch.object(
                scenario.processor, "create_session", side_effect=observed_session,
            ), patch("magnet_provider.controller.AttemptController.live", side_effect=bounded_controller):
                operation = asyncio.create_task(scenario.run())
                try:
                    await asyncio.wait_for(scenario.execute_entered.wait(), 2)
                    controller, = scenario.controllers
                    self.assertIs(type(controller.operation), AttemptExecutor)
                    operation.cancel()
                    await asyncio.wait_for(cleanup_entered.wait(), 2)
                    await asyncio.wait({operation}, timeout=2)
                    self.assertTrue(operation.done())
                    self.assertFalse(cleanup.done())
                    self.assertFalse(controller.work_settled)
                    self.assertIn(controller, scenario.claims.live_owners())
                    with self.assertRaises(asyncio.CancelledError) as caught:
                        await operation
                    self.assertTrue(operation.cancelled())
                    self.assertIsInstance(caught.exception.__cause__, BaseExceptionGroup)
                    pending, errors, seen = [caught.exception.__cause__], [], set()
                    while pending:
                        error = pending.pop()
                        if id(error) in seen:
                            continue
                        seen.add(id(error))
                        errors.append(error)
                        if isinstance(error, BaseExceptionGroup):
                            pending.extend(error.exceptions)
                        if isinstance(error, (ControllerFailed, ExecutionFailed)):
                            pending.append(error.cause)
                            pending.extend(error.cleanup_failures)
                        if error.__cause__ is not None:
                            pending.append(error.__cause__)
                    self.assertIn(status_failure, errors)
                    self.assertTrue(any(isinstance(error, TimeoutError) for error in errors))
                    self.assertEqual(scenario.deliveries[0]._transport.requests, [])
                finally:
                    release_cleanup.set()
                    scenario.release_execute.set()
                    if not operation.done():
                        operation.cancel()
                    await asyncio.gather(operation, return_exceptions=True)
                    if cleanup is not None:
                        await asyncio.shield(cleanup)
                    for controller in scenario.controllers:
                        try:
                            await controller.settle()
                        except ControllerFailed:
                            if not controller.shutdown_ready:
                                raise
