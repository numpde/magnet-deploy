"""Prove Job closure does not revoke an already admitted Attempt."""

from __future__ import annotations

import asyncio
import unittest

import test_run_one as _fixture
from magnet_provider.analysis_contract import AnalysisRequest, AnalysisSucceeded
from magnet_provider.attempt_outcome import AttemptCompleteReceipt
from magnet_provider.attempt_progress import AttemptProgressReporter


class JobClosureAttemptLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_job_preserves_in_progress_attempt_until_completion(
        self,
    ) -> None:
        calls: list[str] = []
        analysis_entered = asyncio.Event()
        closed_observed = asyncio.Event()

        class ClosedJobProtocol(_fixture._ProtocolScript):
            async def read_execution_attempt(
                self,
                execution_attempt_ref: str,
                /,
            ) -> object:
                outcome = await super().read_execution_attempt(
                    execution_attempt_ref
                )
                if len(self.attempt_reads) == 2:
                    closed_observed.set()
                return outcome

        class WaitingSuccessProcessor(_fixture._AnalysisScript):
            async def process(
                self,
                request: AnalysisRequest,
                /,
                *,
                progress: AttemptProgressReporter,
            ) -> AnalysisSucceeded:
                self._calls.append("analysis.process")
                self.requests.append(request)
                self.progress_reporters.append(progress)
                analysis_entered.set()
                await closed_observed.wait()
                return AnalysisSucceeded(
                    _fixture.RESULT_SCHEMA_ID,
                    _fixture.CANONICAL_RESULT,
                )

        observation_waits = 0

        async def observe_after_analysis_starts() -> bool:
            nonlocal observation_waits
            observation_waits += 1
            if observation_waits == 1:
                await analysis_entered.wait()
                return True
            await asyncio.Future()
            raise AssertionError("unreachable")

        client = ClosedJobProtocol(
            calls,
            attempt_read_outcomes=(
                _fixture._attempt_read_response(job_state="open"),
                _fixture._attempt_read_response(job_state="closed"),
            ),
        )
        processor = WaitingSuccessProcessor(
            calls,
            AnalysisSucceeded(
                _fixture.RESULT_SCHEMA_ID,
                _fixture.CANONICAL_RESULT,
            ),
        )

        result = await asyncio.wait_for(
            _fixture._run_one(
                _fixture._selection(),
                authority=_fixture._authority(),
                provider_client=client,
                analysis_processor=processor,
                wait_before_attempt_observation=observe_after_analysis_starts,
            ),
            timeout=5,
        )

        self.assertIs(type(result), AttemptCompleteReceipt)
        self.assertTrue(closed_observed.is_set())
        self.assertEqual(
            client.attempt_reads,
            [_fixture.EXECUTION_ATTEMPT_REF, _fixture.EXECUTION_ATTEMPT_REF],
        )
        self.assertEqual(len(processor.requests), 1)
        self.assertEqual(len(client.complete_commands), 1)
        self.assertEqual(client.fail_commands, [])
        self.assertEqual(calls.count("analysis.process"), 1)
        self.assertEqual(calls.count("attempt.complete"), 1)


if __name__ == "__main__":
    unittest.main()
