"""Keep caller and native cleanup outcomes distinct while joining ownership."""

import asyncio
import unittest

from magnet_provider.native_runner_boot_owner import _join_owned_cleanup


class NativeCleanupCancellationEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_caller_cancellation_and_grouped_cleanup_failure_both_survive(self):
        started, release = asyncio.Event(), asyncio.Event()
        cleanup_failure = BaseExceptionGroup('authored cleanup', (SystemExit(17),))
        async def cleanup():
            started.set()
            await release.wait()
            raise cleanup_failure
        child = asyncio.create_task(cleanup())
        await started.wait()
        observer = asyncio.create_task(_join_owned_cleanup(child))
        try:
            await asyncio.sleep(0)
            observer.cancel('authored observer cancellation')
            await asyncio.sleep(0)
            self.assertFalse(observer.done())
            release.set()
            with self.assertRaises(RuntimeError) as caught:
                await observer
            evidence = caught.exception.__cause__
            self.assertIsInstance(evidence, BaseExceptionGroup)
            self.assertTrue(any(item is cleanup_failure for item in evidence.exceptions))
            self.assertTrue(any(isinstance(item, asyncio.CancelledError)
                                and item.args == ('authored observer cancellation',)
                                for item in evidence.exceptions))
            self.assertTrue(child.done())
        finally:
            release.set()
            await asyncio.gather(child, observer, return_exceptions=True)

    async def test_child_only_cancellation_is_not_fabricated_caller_cancellation(self):
        started, release = asyncio.Event(), asyncio.Event()
        cause = OSError(5, 'authored native cleanup evidence')
        child_cancellation = asyncio.CancelledError('authored child cancellation')
        async def cleanup():
            started.set()
            await release.wait()
            raise child_cancellation from cause
        child = asyncio.create_task(cleanup())
        await started.wait()
        observer = asyncio.create_task(_join_owned_cleanup(child))
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(RuntimeError) as caught:
            await observer
        evidence = caught.exception.__cause__
        self.assertIsInstance(evidence, BaseExceptionGroup)
        self.assertEqual(len(evidence.exceptions), 1)
        self.assertIs(evidence.exceptions[0], child_cancellation)
        self.assertIs(child_cancellation.__cause__, cause)
        self.assertTrue(child.done())
