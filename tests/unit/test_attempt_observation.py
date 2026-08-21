"""Prove the bounded authoritative Attempt observation campaign."""

from __future__ import annotations

import asyncio
import unittest

from magnet_provider.attempt_observation import (
    AttemptExpiredObserved,
    AttemptNotFoundObserved,
    AttemptObservationError,
    AttemptTerminalObserved,
    JobCancellationObserved,
    RunningAttemptObservation,
    begin_attempt_observation,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptNotFound,
    ExecutionAttemptReadUnavailable,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)


JOB_REF = "job:one"
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64


def _response(
    *,
    attempt_state: str = "in_progress",
    job_state: str = "open",
) -> bytes:
    return canonical_json_bytes(
        {
            "execution_attempt_ref": EXECUTION_ATTEMPT_REF,
            "job_ref": JOB_REF,
            "job_state": job_state,
            "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
            "state": attempt_state,
        }
    )


class _ReadScript:
    def __init__(self, outcomes: tuple[object, ...]) -> None:
        self._outcomes = outcomes
        self.reads: list[str] = []

    async def read_execution_attempt(
        self,
        execution_attempt_ref: str,
        /,
    ) -> object:
        if execution_attempt_ref != EXECUTION_ATTEMPT_REF:
            raise AssertionError("unexpected execution Attempt")
        index = len(self.reads)
        if index >= len(self._outcomes):
            raise AssertionError("unexpected Attempt read")
        self.reads.append(execution_attempt_ref)
        outcome = self._outcomes[index]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


async def _accept_availability(_available: bool) -> bool:
    return True


async def _never_observe() -> bool:
    await asyncio.Future()
    raise AssertionError("unreachable")


class AttemptObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_and_closed_jobs_keep_in_progress_attempt_active(self) -> None:
        for job_state in ("open", "closed"):
            with self.subTest(job_state=job_state):
                client = _ReadScript((_response(job_state=job_state),))
                observation = await begin_attempt_observation(
                    provider_client=client,
                    execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                    job_ref=JOB_REF,
                    report_availability=_accept_availability,
                    wait_before_observation=_never_observe,
                    maximum_observation_gap_seconds=45,
                )

                self.assertIs(type(observation), RunningAttemptObservation)
                self.assertIsNone(await observation.aclose())
                self.assertEqual(client.reads, [EXECUTION_ATTEMPT_REF])

    async def test_initial_cancellation_closes_without_observer(self) -> None:
        client = _ReadScript((_response(job_state="cancelled"),))

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=_never_observe,
            maximum_observation_gap_seconds=45,
        )

        self.assertIs(type(observation), JobCancellationObserved)
        self.assertEqual(client.reads, [EXECUTION_ATTEMPT_REF])

    async def test_initial_terminal_snapshot_returns_closed_reason(self) -> None:
        for state in ("succeeded", "failed"):
            with self.subTest(state=state):
                client = _ReadScript((_response(attempt_state=state),))

                observation = await begin_attempt_observation(
                    provider_client=client,
                    execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                    job_ref=JOB_REF,
                    report_availability=_accept_availability,
                    wait_before_observation=_never_observe,
                    maximum_observation_gap_seconds=45,
                )

                self.assertEqual(
                    observation,
                    AttemptTerminalObserved(
                        attempt_state=state,
                        job_state="open",
                    ),
                )
                self.assertEqual(
                    observation.failure_reason,
                    f"attempt_{state}_job_open",
                )

    async def test_expired_snapshot_is_an_authoritative_close(self) -> None:
        observation = await begin_attempt_observation(
            provider_client=_ReadScript((_response(attempt_state="expired"),)),
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=_never_observe,
            maximum_observation_gap_seconds=45,
        )

        self.assertIs(type(observation), AttemptExpiredObserved)

    async def test_initial_read_loss_reports_unavailable_and_recovered(
        self,
    ) -> None:
        client = _ReadScript(
            (
                ExecutionAttemptReadUnavailable(),
                _response(),
            )
        )
        availability: list[bool] = []
        waits = 0
        observer_waiting = asyncio.Event()

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        async def wait() -> bool:
            nonlocal waits
            waits += 1
            if waits == 1:
                return True
            observer_waiting.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=report,
            wait_before_observation=wait,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        await observer_waiting.wait()
        self.assertIsNone(await observation.aclose())

        self.assertEqual(availability, [False, True])
        self.assertEqual(len(client.reads), 2)

    async def test_background_observer_returns_job_cancellation(self) -> None:
        client = _ReadScript(
            (
                _response(),
                _response(job_state="cancelled"),
            )
        )

        async def observe_now() -> bool:
            return True

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=observe_now,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        closed = await observation.completion

        self.assertIs(type(closed), JobCancellationObserved)
        self.assertEqual(await observation.aclose(), closed)
        self.assertEqual(len(client.reads), 2)

    async def test_background_observer_returns_missing_attempt(self) -> None:
        client = _ReadScript(
            (
                _response(),
                ExecutionAttemptNotFound(),
            )
        )

        async def observe_now() -> bool:
            return True

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=observe_now,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        closed = await observation.completion

        self.assertIs(type(closed), AttemptNotFoundObserved)
        self.assertIs(await observation.aclose(), closed)
        self.assertEqual(len(client.reads), 2)

    async def test_observation_loss_is_bounded(self) -> None:
        client = _ReadScript(
            (
                _response(),
                ExecutionAttemptReadUnavailable(),
            )
        )
        waits = 0

        async def wait() -> bool:
            nonlocal waits
            waits += 1
            if waits > 1:
                await asyncio.sleep(0.02)
            return True

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=wait,
            maximum_observation_gap_seconds=0.01,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        with self.assertRaises(AttemptObservationError) as raised:
            await observation.completion

        self.assertEqual(raised.exception.reason, "unavailable_too_long")
        with self.assertRaises(AttemptObservationError) as closed:
            await observation.aclose()
        self.assertEqual(closed.exception.reason, "unavailable_too_long")

    async def test_observer_shutdown_failure_is_bounded(self) -> None:
        client = _ReadScript((_response(),))
        entered = asyncio.Event()

        async def fail_during_shutdown() -> bool:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                raise RuntimeError("private observer cleanup") from None
            raise AssertionError("unreachable")

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=fail_during_shutdown,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        await entered.wait()

        with self.assertRaises(AttemptObservationError) as raised:
            await observation.aclose()
        self.assertEqual(raised.exception.reason, "observer_stop_failed")
        self.assertNotIn("private", str(raised.exception))

    async def test_owner_cancellation_still_joins_observer_cleanup(self) -> None:
        client = _ReadScript((_response(),))
        entered = asyncio.Event()
        cleanup_entered = asyncio.Event()
        cleanup_release = asyncio.Event()
        cleanup_joined = asyncio.Event()

        async def wait() -> bool:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cleanup_entered.set()
                await cleanup_release.wait()
                cleanup_joined.set()
                raise
            raise AssertionError("unreachable")

        observation = await begin_attempt_observation(
            provider_client=client,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=wait,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        await entered.wait()

        closing = asyncio.create_task(observation.aclose())
        await cleanup_entered.wait()
        closing.cancel()
        cleanup_release.set()
        with self.assertRaises(asyncio.CancelledError):
            await closing
        self.assertTrue(cleanup_joined.is_set())

    async def test_handled_earlier_cancellation_does_not_cancel_close(self) -> None:
        entered = asyncio.Event()

        async def wait() -> bool:
            entered.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

        observation = await begin_attempt_observation(
            provider_client=_ReadScript((_response(),)),
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=wait,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        await entered.wait()

        owner = asyncio.current_task()
        assert owner is not None
        owner.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.sleep(0)
        try:
            self.assertIsNone(await observation.aclose())
        finally:
            owner.uncancel()

    async def test_pending_cancellation_is_delivered_after_close(self) -> None:
        entered = asyncio.Event()
        cleanup_joined = asyncio.Event()

        async def wait() -> bool:
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cleanup_joined.set()

        observation = await begin_attempt_observation(
            provider_client=_ReadScript((_response(),)),
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=wait,
            maximum_observation_gap_seconds=45,
        )
        self.assertIs(type(observation), RunningAttemptObservation)
        await entered.wait()

        owner = asyncio.current_task()
        assert owner is not None
        owner.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await observation.aclose()
        finally:
            owner.uncancel()
        self.assertTrue(cleanup_joined.is_set())

    async def test_read_failures_are_bounded(self) -> None:
        cases = (
            (RuntimeError("private transport"), "delivery_exception"),
            (
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
                "protocol_authentication_failed",
            ),
        )
        for outcome, expected_reason in cases:
            with self.subTest(reason=expected_reason):
                with self.assertRaises(AttemptObservationError) as raised:
                    await begin_attempt_observation(
                        provider_client=_ReadScript((outcome,)),
                        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                        job_ref=JOB_REF,
                        report_availability=_accept_availability,
                        wait_before_observation=_never_observe,
                        maximum_observation_gap_seconds=45,
                    )
                self.assertEqual(raised.exception.reason, expected_reason)
                self.assertNotIn("private", str(raised.exception))
                self.assertIsNone(raised.exception.__context__)

    async def test_missing_attempt_is_authoritative_observation(self) -> None:
        observation = await begin_attempt_observation(
            provider_client=_ReadScript((ExecutionAttemptNotFound(),)),
            execution_attempt_ref=EXECUTION_ATTEMPT_REF,
            job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=_never_observe,
            maximum_observation_gap_seconds=45,
        )

        self.assertIs(type(observation), AttemptNotFoundObserved)

    async def test_callback_failures_are_bounded(self) -> None:
        async def pacing_failure() -> bool:
            raise RuntimeError("private pacing detail")

        with self.assertRaises(AttemptObservationError) as pacing:
            await begin_attempt_observation(
                provider_client=_ReadScript(
                    (ExecutionAttemptReadUnavailable(),)
                ),
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                job_ref=JOB_REF,
                report_availability=_accept_availability,
                wait_before_observation=pacing_failure,
                maximum_observation_gap_seconds=45,
            )
        self.assertEqual(pacing.exception.reason, "pacing_exception")
        self.assertIsNone(pacing.exception.__context__)

        async def report_failure(_available: bool) -> bool:
            raise RuntimeError("private publication detail")

        async def continue_observation() -> bool:
            return True

        with self.assertRaises(AttemptObservationError) as publication:
            await begin_attempt_observation(
                provider_client=_ReadScript(
                    (ExecutionAttemptReadUnavailable(),)
                ),
                execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                job_ref=JOB_REF,
                report_availability=report_failure,
                wait_before_observation=continue_observation,
                maximum_observation_gap_seconds=45,
            )
        self.assertEqual(
            publication.exception.reason,
            "availability_callback_exception",
        )
        self.assertIsNone(publication.exception.__context__)


if __name__ == "__main__":
    unittest.main()
