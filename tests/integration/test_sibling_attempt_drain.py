"""A failed lane must not abandon another lane's selected report."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.provider_status import ProviderStatusBoard
from magnet_provider.provider_supervision import run_process_operations, run_with_shutdown_drain
from provider_core.execution import ExecutionStopRequested
from test_live_attempt_controller import KIND, _ObservedEmbeddedProcessor, _Scenario, _response


OTHER_KIND = KIND + '_other'


class _OtherProcessor(_ObservedEmbeddedProcessor):
    @property
    def analysis_kind_ref(self):
        return OTHER_KIND


class SiblingAttemptDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_fatal_preflight_preserves_sibling_report_until_ack(self):
        for fatal_type in (SystemExit, KeyboardInterrupt):
            with self.subTest(fatal_type=fatal_type.__name__), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'a').mkdir()
                (root / 'b').mkdir()
                a = _Scenario(root / 'a')
                b = _Scenario(root / 'b', claims=a.claims)
                implementation = replace(
                    b.lane.configured.implementation,
                    identity=AnalysisImplementationIdentity('fixture_b', OTHER_KIND),
                )
                b.processor = _OtherProcessor(b)
                b.lane = replace(
                    b.lane,
                    configured=replace(b.lane.configured, implementation=implementation),
                    authority=replace(b.lane.authority, generation=replace(
                        b.lane.authority.generation, analysis_kind_ref=OTHER_KIND,
                    )),
                    processor=b.processor,
                )
                stop, force = asyncio.Event(), asyncio.Event()
                status = ProviderStatusBoard(root / 'status', ('fixture', 'fixture_b'), stop)
                a.status = b.status = status
                a.forced = b.forced = force
                a.refuse_delivery = True
                a.delivery_refusal_status = 429
                fault = fatal_type('authored preflight failure')

                async def fail_input(*args, **kwargs):
                    await a.delivery_entered.wait()
                    raise fault

                b.intake.job_input = fail_input

                async def first(_pace):
                    await a.run('job:a')
                    return 0

                async def second(_pace):
                    await b.run('job:b', kind=OTHER_KIND)
                    return 0

                async def operation(pace):
                    return await run_process_operations(
                        pace, operations=(('fixture', first), ('fixture_b', second)), stop_event=stop,
                    )

                async def force_close():
                    force.set()

                with patch('provider_core.execution.random.uniform', return_value=.01):
                    task = asyncio.create_task(run_with_shutdown_drain(
                        operation, pace=a.pace, task_name='fatal-preflight-drain', status_board=status,
                        shutdown_drain_timeout=2, force_close=force_close,
                    ))
                    try:
                        await asyncio.wait_for(stop.wait(), 2)
                        self.assertFalse(task.done())
                        self.assertFalse(a.controllers[0].shutdown_ready)
                        self.assertNotIn('ack:job:a', a.order)
                        a.refuse_delivery = False
                        with self.assertRaises(BaseExceptionGroup) as caught:
                            await asyncio.wait_for(task, 3)
                        def members(error):
                            if isinstance(error, BaseExceptionGroup):
                                return [leaf for child in error.exceptions for leaf in members(child)]
                            return [error]
                        self.assertTrue(any(error is fault for error in members(caught.exception)))
                        requests = a.deliveries[0]._transport.requests
                        self.assertGreaterEqual(len(requests), 2)
                        self.assertTrue(all(request.content == requests[0].content for request in requests))
                        self.assertEqual(a.order.count('ack:job:a'), 1)
                        self.assertTrue(a.controllers[0].shutdown_ready)
                    finally:
                        a.refuse_delivery = False
                        stop.set()
                        force.set()
                        await asyncio.gather(task, return_exceptions=True)

    async def test_fault_stops_admission_and_retains_other_report_until_ack(self):
        await self._check_sibling_failure(after_stop=False)

    async def test_scientific_cutoff_does_not_abandon_other_report(self):
        await self._check_sibling_failure(after_stop=True)

    async def _check_sibling_failure(self, *, after_stop):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'a').mkdir()
            (root / 'b').mkdir()
            a = _Scenario(root / 'a')
            b = _Scenario(root / 'b', claims=a.claims)
            implementation = replace(
                b.lane.configured.implementation,
                identity=AnalysisImplementationIdentity('fixture_b', OTHER_KIND),
            )
            b.processor = _OtherProcessor(b)
            b.lane = replace(
                b.lane,
                configured=replace(b.lane.configured, implementation=implementation),
                authority=replace(b.lane.authority, generation=replace(
                    b.lane.authority.generation, analysis_kind_ref=OTHER_KIND,
                )),
                processor=b.processor,
            )
            original_api = b.api

            def api(*, intake=False):
                result = original_api(intake=intake)
                exchange = result._transport.exchange

                async def matching_exchange(request, **settings):
                    response = await exchange(request, **settings)
                    if request.url.path.endswith('/start') and response.status == 200:
                        document = json.loads(response.body)
                        document['analysis_kind_ref'] = OTHER_KIND
                        return _response(document)
                    return response

                result._transport.exchange = matching_exchange
                return result

            b.api = api
            stop, force = asyncio.Event(), asyncio.Event()
            status = ProviderStatusBoard(root / 'status', ('fixture', 'fixture_b'), stop)
            a.status = b.status = status
            a.forced = b.forced = force
            a.refuse_delivery = True
            a.delivery_refusal_status = 429
            fault_release = asyncio.Event()
            fault = RuntimeError('authored scientific callback failure')
            original_create = b.processor.create_session

            def failing_session(**settings):
                session = original_create(**settings)

                async def execute(*args, **kwargs):
                    b.execute_entered.set()
                    await fault_release.wait()
                    self.assertFalse(stop.is_set())
                    raise fault

                session.execute = execute
                return session

            if after_stop:
                b.release_execute.clear()
            else:
                b.processor.create_session = failing_session

            async def first(_pace):
                await a.run('job:a')
                return 0

            async def second(_pace):
                await b.run('job:b', kind=OTHER_KIND)
                return 0

            async def operation(pace):
                return await run_process_operations(
                    pace, operations=(('fixture', first), ('fixture_b', second)), stop_event=stop,
                )

            async def force_close():
                force.set()

            with patch('provider_core.execution.random.uniform', return_value=.01):
                task = asyncio.create_task(run_with_shutdown_drain(
                    operation, pace=a.pace, task_name='two-lane-drain', status_board=status,
                    shutdown_drain_timeout=.02 if after_stop else 2, force_close=force_close,
                ))
                try:
                    await asyncio.wait_for(asyncio.gather(
                        a.delivery_entered.wait(), b.execute_entered.wait(),
                    ), 3)
                    if after_stop:
                        stop.set()
                        await asyncio.wait_for(force.wait(), 2)
                    else:
                        fault_release.set()
                        await asyncio.wait_for(stop.wait(), 2)
                    self.assertFalse(task.done())
                    self.assertFalse(a.controllers[0].shutdown_ready)
                    self.assertNotIn('ack:job:a', a.order)
                    a.refuse_delivery = False
                    with self.assertRaises(Exception) as caught:
                        await asyncio.wait_for(task, 3)
                    if after_stop:
                        self.assertIsInstance(caught.exception.cause.cause, ExecutionStopRequested)
                    else:
                        self.assertIs(b.controllers[0].last_failure.cause.cause, fault)
                        self.assertIs(caught.exception.cause.cause, fault)
                    self.assertEqual(a.order.count('ack:job:a'), 1)
                    self.assertTrue(a.controllers[0].shutdown_ready)
                finally:
                    a.refuse_delivery = False
                    b.release_execute.set()
                    fault_release.set()
                    stop.set()
                    force.set()
                    await asyncio.gather(task, return_exceptions=True)
