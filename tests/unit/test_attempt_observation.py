"""Prove the bounded authoritative Attempt observation campaign."""

from __future__ import annotations

import asyncio
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.api import ProviderAPI
from provider_core.signing import SigningIdentity
from provider_core.transport import HttpResponse

from magnet_provider.attempt_observation import (
    AttemptExpiredObserved,
    AttemptNotFoundObserved,
    AttemptObservationError,
    AttemptTerminalObserved,
    JobCancellationObserved,
    RunningAttemptObservation,
    begin_attempt_observation,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_events import PROVIDER_EVENT_TYPES


JOB_REF = "job:one"
EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
PROVIDER_ATTEMPT_KEY = "provider:attempt:observation-test"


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
            "schema_id": "nmr.provider.execution_attempt_read_response.v1",
            "state": attempt_state,
        }
    )


def _http_response(status: int, *, body: bytes = b"") -> HttpResponse:
    content_type = b"application/json" if status == 200 else b"application/problem+json"
    if status in (401, 404):
        kind, code = {
            401: ("authentication-failed", "authentication_failed"),
            404: ("not-found", "resource_not_found"),
        }[status]
        body = canonical_json_bytes({
            "type": "urn:nmr-api:problem:" + kind,
            "title": "API refusal",
            "status": status,
            "instance": "urn:nmr-api:request:request%3Aobservation-test",
            "request_id": "request:observation-test",
            "code": code,
            "detail": "private response detail",
        })
    return HttpResponse(status, (
        (b"nmr-api-topology", b"dev-local"),
        (b"cache-control", b"no-store"),
        (b"content-type", content_type),
        (b"x-request-id", b"request:observation-test"),
    ), body)


class _ReadScript:
    def __init__(self, outcomes: tuple[object, ...]) -> None:
        self._outcomes = outcomes
        self.reads: list[str] = []
        self.retirement_confirmed = True
        self.pending_owner = None
        self.last_failure = None
        self.retirements = 0
        self.api = ProviderAPI(
            SigningIdentity(
                "https://nmr.example", "credential:provider:one",
                Ed25519PrivateKey.generate(),
            ),
            self, expected_topology="dev-local",
        )

    async def exchange(self, request, *, maximum_bytes, owner):
        if owner is not self.api:
            raise AssertionError("Attempt observation changed exchange owner")
        if request.method != "GET" or request.url.raw_path != (
            "/provider/v1/execution-attempts/" + EXECUTION_ATTEMPT_REF
        ).encode("ascii"):
            raise AssertionError("unexpected Attempt observation request")
        index = len(self.reads)
        if index >= len(self._outcomes):
            raise AssertionError("unexpected Attempt read")
        self.reads.append(EXECUTION_ATTEMPT_REF)
        self.pending_owner = owner
        self.retirement_confirmed = False
        outcome = self._outcomes[index]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if type(outcome) is HttpResponse else _http_response(200, body=outcome)

    async def retire(self, *, owner):
        if owner is not self.api or owner is not self.pending_owner:
            raise AssertionError("Attempt observation changed retirement owner")
        self.retirements += 1
        self.pending_owner = None
        self.retirement_confirmed = True


async def _accept_availability(_available: bool) -> bool:
    return True


async def _never_observe() -> bool:
    await asyncio.Future()
    raise AssertionError("unreachable")


class AttemptObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.messages: list[str] = []
        self.event_logging = ProviderEventLogging(_destinations={
            event_type: self.messages.append for event_type in PROVIDER_EVENT_TYPES
        })

    async def test_open_and_closed_jobs_keep_in_progress_attempt_active(self) -> None:
        for job_state in ("open", "closed"):
            with self.subTest(job_state=job_state):
                client = _ReadScript((_response(job_state=job_state),))
                observation = await begin_attempt_observation(
                    observation_api=client.api,
                    event_logging=self.event_logging,
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
                    observation_api=client.api,
                    event_logging=self.event_logging,
                    provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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

    async def test_expired_snapshot_is_an_authoritative_close(self) -> None:
        observation = await begin_attempt_observation(
            observation_api=_ReadScript((_response(attempt_state="expired"),)).api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
        unavailable = _http_response(503)
        unavailable = HttpResponse(unavailable.status, (*unavailable.headers, (b"retry-after", b"120")), unavailable.body)
        client = _ReadScript(
            (
                unavailable,
                _response(),
            )
        )
        availability: list[bool] = []
        waits = 0
        minimum_delays = []
        observer_waiting = asyncio.Event()

        async def report(available: bool) -> bool:
            availability.append(available)
            return True

        async def wait(minimum_delay_seconds=None) -> bool:
            if minimum_delay_seconds is not None:
                minimum_delays.append(minimum_delay_seconds)
                return True
            nonlocal waits
            waits += 1
            if waits == 1:
                return True
            observer_waiting.set()
            await asyncio.Future()
            raise AssertionError("unreachable")

        observation = await begin_attempt_observation(
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
        self.assertEqual(client.retirements, 1)
        self.assertEqual(minimum_delays, [120])
        self.assertNotIn("private", "\n".join(self.messages))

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
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
                _http_response(404),
            )
        )

        async def observe_now() -> bool:
            return True

        observation = await begin_attempt_observation(
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
                _http_response(503),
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
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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

    async def test_cancelled_read_with_failed_retirement_cannot_certify_observer_closure(self):
        entered = asyncio.Event()

        class UnsettledRead(_ReadScript):
            async def exchange(self, request, **options):
                if self.reads:
                    entered.set()
                    await asyncio.Future()
                return await super().exchange(request, **options)

            async def retire(self, *, owner):
                self.assert_owner = owner is self.api
                raise OSError(13, "private retirement marker")

        client = UnsettledRead((_response(),))

        async def observe_now():
            return True

        observation = await begin_attempt_observation(
            observation_api=client.api, event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
            execution_attempt_ref=EXECUTION_ATTEMPT_REF, job_ref=JOB_REF,
            report_availability=_accept_availability,
            wait_before_observation=observe_now, maximum_observation_gap_seconds=45,
        )
        await entered.wait()
        with self.assertRaises(AttemptObservationError) as raised:
            await observation.aclose()
        self.assertEqual(raised.exception.reason, "observer_stop_failed")
        self.assertTrue(client.assert_owner)
        self.assertIn('"errno": 13', "\n".join(self.messages))
        self.assertNotIn("private retirement marker", "\n".join(self.messages))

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
            observation_api=client.api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
            observation_api=_ReadScript((_response(),)).api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
            observation_api=_ReadScript((_response(),)).api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
                _http_response(401),
                "api_read_failed",
            ),
        )
        for outcome, expected_reason in cases:
            with self.subTest(reason=expected_reason):
                with self.assertRaises(AttemptObservationError) as raised:
                    await begin_attempt_observation(
                        observation_api=_ReadScript((outcome,)).api,
                        event_logging=self.event_logging,
                        provider_attempt_key=PROVIDER_ATTEMPT_KEY,
                        execution_attempt_ref=EXECUTION_ATTEMPT_REF,
                        job_ref=JOB_REF,
                        report_availability=_accept_availability,
                        wait_before_observation=_never_observe,
                        maximum_observation_gap_seconds=45,
                    )
                self.assertEqual(raised.exception.reason, expected_reason)
                self.assertNotIn("private", str(raised.exception))
                self.assertIsNone(raised.exception.__context__)
                self.assertNotIn("private", "\n".join(self.messages))

    async def test_missing_attempt_is_authoritative_observation(self) -> None:
        observation = await begin_attempt_observation(
            observation_api=_ReadScript((_http_response(404),)).api,
            event_logging=self.event_logging,
            provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
                observation_api=_ReadScript((_http_response(503),)).api,
                event_logging=self.event_logging,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
                observation_api=_ReadScript((_http_response(503),)).api,
                event_logging=self.event_logging,
                provider_attempt_key=PROVIDER_ATTEMPT_KEY,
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
