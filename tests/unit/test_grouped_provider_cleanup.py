"""A grouped failure cannot skip other owned provider cleanup."""

import asyncio
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.provider_cleanup import close_server_and_services, join_cleanup_task
from magnet_provider.provider_process import _finish_provider_lifetime, _settle_attempts


def _failure():
    return BaseExceptionGroup('authored cleanup failure', (KeyboardInterrupt('private'),))


class GroupedProviderCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_fatal_attempt_cleanup_does_not_skip_next_owner(self):
        fatal = SystemExit(17)
        class Owner:
            shutdown_ready = False
            work_settled = False
            operation = None
        first, second = Owner(), Owner()
        first.settle = AsyncMock(side_effect=fatal)
        async def finish_second():
            second.shutdown_ready = second.work_settled = True
        second.settle = AsyncMock(side_effect=finish_second)
        failures = {}
        try:
            ready = await _settle_attempts(Mock(live_owners=Mock(return_value=(first, second))), (), failures)
        except BaseException as error:
            self.fail(f'raw fatal escaped before second owner: {type(error).__name__}')
        self.assertFalse(ready)
        second.settle.assert_awaited_once()
        self.assertIn(fatal, failures[first].exceptions)

    async def test_raw_fatal_hello_does_not_skip_other_ports(self):
        fatal = SystemExit(17)
        hello = Mock(retire=AsyncMock(side_effect=fatal))
        intake = Mock(retire=AsyncMock())
        service = SimpleNamespace(identity=AnalysisImplementationIdentity('first', 'first_analysis'),
                                  aclose=AsyncMock())
        failures = {}
        try:
            result = await close_server_and_services(
                ((service, intake),), event_logging=Mock(), failures=failures,
                diagnostics={}, hello_api=hello,
            )
        except BaseException as error:
            self.fail(f'raw fatal Hello escaped before other owners: {type(error).__name__}')
        intake.retire.assert_awaited_once_with(owner=intake)
        service.aclose.assert_awaited_once()
        self.assertIn(fatal, failures[(None, None, 'hello_api_retire')].exceptions)
        self.assertTrue(any(error is failures[(None, None, 'hello_api_retire')] for error in result))

    async def test_raw_fatal_intake_does_not_skip_later_intake_and_runtimes(self):
        fatal = SystemExit(17)
        intake_a, intake_b = Mock(retire=AsyncMock(side_effect=fatal)), Mock(retire=AsyncMock())
        first = SimpleNamespace(identity=AnalysisImplementationIdentity('first', 'first_analysis'), aclose=AsyncMock())
        second = SimpleNamespace(identity=AnalysisImplementationIdentity('second', 'second_analysis'), aclose=AsyncMock())
        failures = {}
        try:
            result = await close_server_and_services(
                ((first, intake_a), (second, intake_b)), event_logging=Mock(), failures=failures,
                diagnostics={}, hello_api=None,
            )
        except BaseException as error:
            self.fail(f'raw fatal intake escaped before other owners: {type(error).__name__}')
        intake_b.retire.assert_awaited_once_with(owner=intake_b)
        first.aclose.assert_awaited_once()
        second.aclose.assert_awaited_once()
        retained = failures[('first', 'intake_api', 'intake_api_retire')]
        self.assertIn(fatal, retained.exceptions)
        self.assertTrue(any(error is retained for error in result))

    def test_raw_fatal_runtime_does_not_cancel_gated_sibling(self):
        script = textwrap.dedent('''
            import asyncio
            from types import SimpleNamespace
            from unittest.mock import AsyncMock, Mock
            from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
            from magnet_provider.provider_cleanup import close_server_and_services
            async def main():
                started, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
                fatal = SystemExit(17)
                async def first_close():
                    await started.wait()
                    raise fatal
                async def second_close():
                    started.set()
                    await release.wait()
                    done.set()
                first = SimpleNamespace(identity=AnalysisImplementationIdentity('first', 'first_analysis'), aclose=first_close)
                second = SimpleNamespace(identity=AnalysisImplementationIdentity('second', 'second_analysis'), aclose=second_close)
                api1, api2 = Mock(retire=AsyncMock()), Mock(retire=AsyncMock())
                failures = {}
                task = asyncio.create_task(close_server_and_services(((first, api1), (second, api2)),
                    event_logging=Mock(), failures=failures, diagnostics={}, hello_api=None))
                await started.wait()
                await asyncio.sleep(0.05)
                assert not task.done(), 'sibling was not retained'
                release.set()
                result = await task
                assert done.is_set()
                assert fatal in failures[('first', 'runtime', 'analysis_runtime_close')].exceptions
                assert any(item is failures[('first', 'runtime', 'analysis_runtime_close')] for item in result)
            asyncio.run(main())
        ''')
        result = subprocess.run([sys.executable, '-B', '-c', script], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8'))

    async def test_cancelled_join_preserves_independent_grouped_child_failure(self):
        failure = _failure()
        started, release = asyncio.Event(), asyncio.Event()
        async def cleanup():
            started.set()
            await release.wait()
            raise failure
        child = asyncio.create_task(cleanup())
        await started.wait()
        owner = asyncio.create_task(join_cleanup_task(child))
        await asyncio.sleep(0)
        owner.cancel('authored cancellation')
        await asyncio.sleep(0)
        self.assertFalse(owner.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError) as caught:
            await owner
        self.assertIs(caught.exception.__cause__, failure)
        self.assertTrue(child.done())

    async def test_lifetime_stays_held_until_grouped_owner_really_settles(self):
        failure = _failure()
        class Owner:
            shutdown_ready = False
            work_settled = False
            operation = None
        first, second = Owner(), Owner()
        async def settle_first():
            if first.settle.await_count == 1:
                raise failure
            first.work_settled = first.shutdown_ready = True
        async def settle_second():
            second.work_settled = second.shutdown_ready = True
        first.settle = AsyncMock(side_effect=settle_first)
        second.settle = AsyncMock(side_effect=settle_second)
        claims = Mock(live_owners=Mock(return_value=(first, second)))
        lifetime = Mock()
        sleeping, release = asyncio.Event(), asyncio.Event()
        async def hold_retry(_seconds):
            sleeping.set()
            await release.wait()
        with patch('magnet_provider.provider_process.close_server_and_services', new=AsyncMock(return_value=())), \
                patch('magnet_provider.provider_process.ProviderEventLogging.load', return_value=Mock()), \
                patch('magnet_provider.provider_process.asyncio.sleep', new=hold_retry):
            task = asyncio.create_task(_finish_provider_lifetime(
                lifetime, claims, (), None, Mock(), (), {}, {},
            ))
            waiter = asyncio.create_task(sleeping.wait())
            try:
                await asyncio.wait((task, waiter), timeout=1, return_when=asyncio.FIRST_COMPLETED)
                self.assertTrue(sleeping.is_set(), 'cleanup escaped before retaining the live owner')
                self.assertFalse(task.done())
                lifetime.close.assert_not_called()
                self.assertTrue(second.shutdown_ready)
                release.set()
                result = await task
                self.assertTrue(any(error is failure for error in result))
                lifetime.close.assert_called_once_with()
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, waiter, return_exceptions=True)

    async def test_attempt_failure_keeps_first_owned_and_settles_second(self):
        failure = _failure()
        # Controllers are indexed by identity in the real registry.
        class Owner:
            pass
        one, two = Owner(), Owner()
        one.shutdown_ready = one.work_settled = False
        one.operation = None
        one.settle = AsyncMock(side_effect=failure)
        two.shutdown_ready = two.work_settled = False
        two.operation = None
        async def finish_two():
            two.work_settled = two.shutdown_ready = True
        two.settle = AsyncMock(side_effect=finish_two)
        claims = Mock(live_owners=Mock(return_value=(one, two)))
        failures = {}
        try:
            ready = await _settle_attempts(claims, (), failures)
        except BaseException as error:
            self.fail(f'first owner escaped before later cleanup: {type(error).__name__}')
        self.assertFalse(ready)
        self.assertIs(failures[one], failure)
        self.assertFalse(one.shutdown_ready)
        two.settle.assert_awaited_once()
        self.assertTrue(two.shutdown_ready)

    async def test_hello_failure_keeps_evidence_and_retires_all_other_ports(self):
        failure = _failure()
        hello = Mock(retire=AsyncMock(side_effect=failure))
        intake = Mock(retire=AsyncMock())
        service = SimpleNamespace(identity=AnalysisImplementationIdentity('first', 'first_analysis'),
                                  aclose=AsyncMock())
        failures, diagnostics = {}, {}
        try:
            result = await close_server_and_services(
                ((service, intake),), event_logging=Mock(), failures=failures,
                diagnostics=diagnostics, hello_api=hello,
            )
        except BaseException as error:
            self.fail(f'Hello failure escaped before other cleanup: {type(error).__name__}')
        intake.retire.assert_awaited_once_with(owner=intake)
        service.aclose.assert_awaited_once()
        self.assertIs(failures[(None, None, 'hello_api_retire')], failure)
        self.assertTrue(any(error is failure for error in result))

    async def test_runtime_failure_does_not_cancel_second_runtime_cleanup(self):
        failure = _failure()
        completed = asyncio.Event()
        async def later_close():
            await asyncio.sleep(0)
            completed.set()
        first = SimpleNamespace(identity=AnalysisImplementationIdentity('first', 'first_analysis'),
                                aclose=AsyncMock(side_effect=failure))
        second = SimpleNamespace(identity=AnalysisImplementationIdentity('second', 'second_analysis'),
                                 aclose=AsyncMock(side_effect=later_close))
        intake_a, intake_b = Mock(retire=AsyncMock()), Mock(retire=AsyncMock())
        failures, diagnostics = {}, {}
        try:
            result = await close_server_and_services(
                ((first, intake_a), (second, intake_b)), event_logging=Mock(),
                failures=failures, diagnostics=diagnostics, hello_api=None,
            )
        except BaseException as error:
            self.fail(f'first runtime escaped before sibling settled: {type(error).__name__}')
        self.assertTrue(completed.is_set())
        self.assertIs(failures[('first', 'runtime', 'analysis_runtime_close')], failure)
        self.assertTrue(any(error is failure for error in result))
