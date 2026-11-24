"""Compose Magnet intake and scientific sessions with the installed live SDK."""

import asyncio
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.api import ProviderAPI
from provider_core.controller import AttemptController, ControllerFailed
from provider_core.delivery_client import DeliveryClient, DeliveryEndpoint
from provider_core.execution import AttemptExecutor
from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts, INPUT_SCHEMA, RESPONSE_SCHEMA, VerifiedJobInput
from provider_core.ownership import AttemptClaims, LiveAttemptLimits, LiveCapacityFull
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.transport import HttpResponse

from magnet_provider.analysis_contract import AnalysisFailurePolicy, AnalysisFailureRule, RunAuthority
from magnet_provider.analysis_implementation import AnalysisImplementation, AnalysisImplementationIdentity
from magnet_provider.analysis_lane import ConfiguredAnalysisLane, RunningAnalysisLane
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.controller import SelectedJobDisposition, lane_scope, run_selected_job
from magnet_provider.provider_policy import AnalysisLanePolicy
from magnet_provider.provider_status import ProviderStatusBoard
from magnet_provider.provider_supervision import run_with_shutdown_drain
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
from magnet_provider.run_outcome import FatalRunError
from magnet_provider_bindings.embedded_fixture.binding_config_v1 import EmbeddedFixtureBindingConfig
from magnet_provider_bindings.embedded_fixture.processor import EmbeddedFixtureProcessor, RESULT_SCHEMA_ID


ORIGIN = "https://api.example.test"
PROVIDER = "provider:fixture"
KIND = "embedded_fixture_analysis"
CREATED = datetime(2026, 10, 27, tzinfo=UTC)


def _response(document, *, status=200):
    return HttpResponse(status, (
        (b"nmr-api-topology", b"dev-local"), (b"cache-control", b"no-store"),
        (b"content-type", b"application/json"),
    ), canonical_json_bytes(document))


def _start_refusal(status, code):
    request_id = "request:permanent-start-refusal"
    kind = "not-found" if status == 404 else "operation-conflict"
    return HttpResponse(status, (
        (b"nmr-api-topology", b"dev-local"), (b"cache-control", b"no-store"),
        (b"content-type", b"application/problem+json"), (b"x-request-id", request_id.encode()),
    ), canonical_json_bytes({
        "type": "urn:nmr-api:problem:" + kind, "title": "Authored refusal", "status": status,
        "instance": "urn:nmr-api:request:permanent-start-refusal", "request_id": request_id,
        "code": code, "detail": "PRIVATE_SERVER_DETAIL",
    }))


class _ApiTransport:
    """Supply authenticated endpoint replies; leave parsing and admission real."""

    retirement_confirmed = True
    pending_owner = None
    last_failure = None
    exchange_seconds = 1
    retirement_seconds = 1

    def __init__(self, scenario, *, intake):
        self.scenario, self.intake = scenario, intake
        self.requests = []

    async def retire(self, *, owner):
        self.retirement_confirmed = True
        self.pending_owner = None

    async def exchange(self, request, *, maximum_bytes, owner):
        self.requests.append(request)
        scenario = self.scenario
        if self.intake:
            if request.method != "GET" or not request.url.path.endswith("/input"):
                raise AssertionError("Intake performed an unexpected mutation")
            job = request.url.path.split("/")[-2]
            content = scenario.inputs[job]
            scenario.order.append("input:" + job)
            return _response({
                "schema_id": RESPONSE_SCHEMA, "input_schema_id": INPUT_SCHEMA,
                "job_ref": job, "input_fingerprint": "sha256:" + sha256(content).hexdigest(),
                "input_byte_length": len(content),
                "canonical_input_base64": b64encode(content).decode(),
            })
        if request.url.path.endswith("/start"):
            body = json.loads(request.content)
            self.job = body["job_ref"]
            self.attempt = "execution_attempt:sha256:" + sha256(self.job.encode()).hexdigest()
            scenario.order.append("start:" + self.job)
            if scenario.pause_start:
                scenario.start_entered.set()
                await scenario.release_start.wait()
                if scenario.pause_start_refuse:
                    return _response({"maintenance": True}, status=503)
            if scenario.start_refusal is not None:
                return _start_refusal(*scenario.start_refusal)
            return _response({
                "schema_id": "nmr.provider.execution_attempt_start_response.v1",
                "execution_attempt_ref": self.attempt, "job_ref": self.job,
                "analysis_kind_ref": KIND, "provider_ref": PROVIDER,
                "replayed": scenario.replayed, "state": scenario.start_state,
                "started_at": "2026-10-27T00:00:00Z",
            })
        if request.url.path != "/provider/v1/execution-attempts/" + self.attempt + (
            "/progress" if request.method == "PUT" else ""
        ):
            raise AssertionError("Unexpected Attempt endpoint")
        if request.method == "PUT":
            body = json.loads(request.content)
            return _response({
                "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
                "execution_attempt_ref": self.attempt, "phase": body["phase"],
                "condition_code": body["condition_code"], "updated_at": "2026-10-27T00:00:01Z",
            })
        scenario.order.append("observe:" + self.job)
        return _response({
            "schema_id": "nmr.provider.execution_attempt_read_response.v1",
            "execution_attempt_ref": self.attempt, "job_ref": self.job,
            "state": "in_progress",
            "job_state": "cancelled" if scenario.cancel_after_result and scenario.processor.executed else scenario.job_state,
        })


class _DeliveryTransport:
    """Return authored intake acknowledgements for real SDK body validation."""

    retirement_confirmed = True
    pending_owner = None
    last_failure = None

    def __init__(self, scenario):
        self.scenario, self.requests = scenario, []

    async def retire(self, *, owner):
        self.retirement_confirmed = True

    async def exchange(self, request, *, maximum_bytes, owner):
        self.requests.append(request)
        self.scenario.delivery_entered.set()
        if self.scenario.refuse_delivery or (self.scenario.retry_delivery and len(self.requests) == 1):
            return _response({}, status=self.scenario.delivery_refusal_status)
        operation, attempt = request.url.path.split("/")[-2:]
        self.scenario.order.append("ack:" + request.headers["NMR-Job-Ref"])
        return _response({
            "api_origin": ORIGIN, "provider_ref": PROVIDER,
            "job_ref": request.headers["NMR-Job-Ref"], "execution_attempt_ref": attempt,
            "operation": operation, "body_sha256": "sha256:" + sha256(request.content).hexdigest(),
        })


class _ObservedEmbeddedProcessor(EmbeddedFixtureProcessor):
    def __init__(self, scenario):
        super().__init__(EmbeddedFixtureBindingConfig("configured result"))
        self.scenario, self.sessions = scenario, []
        self.executed = False

    async def ensure_ready(self):
        self.scenario.order.append("ready")
        return await super().ensure_ready()

    def create_session(self, **settings):
        session = super().create_session(**settings)
        prepare, execute = session.prepare, session.execute

        async def observe_prepare(acknowledged, instructions, *, report_condition):
            self.scenario.order.append("prepare:" + instructions.job_ref)
            return await prepare(acknowledged, instructions, report_condition=report_condition)

        async def observe_execute(prepared, *, report_condition):
            self.scenario.order.append("execute")
            self.scenario.execute_entered.set()
            await self.scenario.release_execute.wait()
            result = await execute(prepared, report_condition=report_condition)
            self.executed = True
            return result

        session.prepare = AsyncMock(side_effect=observe_prepare)
        session.execute = AsyncMock(side_effect=observe_execute)
        session.retire = AsyncMock(wraps=session.retire)
        self.sessions.append(session)
        return session


class _Runtime:
    async def interrupt(self):
        pass

    async def aclose(self):
        pass


class _Scenario:
    def __init__(self, directory, *, claims=None):
        self.inputs, self.order = {}, []
        self.replayed, self.start_state = False, "in_progress"
        self.start_refusal, self.job_state = None, "open"
        self.pause_start = self.cancel_after_result = False
        self.pause_start_refuse = True
        self.refuse_delivery = self.retry_delivery = False
        self.delivery_refusal_status = 503
        self.start_entered, self.release_start = asyncio.Event(), asyncio.Event()
        self.execute_entered, self.release_execute = asyncio.Event(), asyncio.Event()
        self.delivery_entered = asyncio.Event()
        self.release_execute.set()
        self.forced = asyncio.Event()
        self.claims = AttemptClaims.live() if claims is None else claims
        self.controllers, self.apis, self.deliveries, self.verified = [], [], [], []
        self.processor = _ObservedEmbeddedProcessor(self)
        self.status = ProviderStatusBoard(Path(directory) / "status", ("fixture",), asyncio.Event())
        scope = CreatedAtWindow(CREATED)
        failure_policy = AnalysisFailurePolicy((AnalysisFailureRule("blank_input", None),))
        implementation = AnalysisImplementation(
            identity=AnalysisImplementationIdentity("fixture", KIND), runner_requirement=None,
            result_schema_id=RESULT_SCHEMA_ID, maximum_result_bytes=1024,
            failure_policy_path=Path("/fixture/failure.toml"), parse_failure_policy=lambda _: failure_policy,
            hello_description_path=Path("/fixture/hello.md"), prepare=lambda: None,
        )
        self.lane = RunningAnalysisLane(
            configured=ConfiguredAnalysisLane(implementation, AnalysisLanePolicy(
                generation_id="live-test", generation_scope=scope, feed_page_size=10,
                feed_maximum_pages=2, operational_poll_interval_seconds=1,
                maximum_cancellation_observation_gap_seconds=90,
                analysis_unavailable_initial_retry_interval_seconds=1,
                analysis_unavailable_maximum_retry_interval_seconds=2,
            )),
            authority=RunAuthority(RunGenerationIdentity(PROVIDER, KIND, "live-test", scope),
                                   RESULT_SCHEMA_ID, 1024, failure_policy),
            runtime_owner=_Runtime(), processor=self.processor,
        )
        self.intake = self.api(intake=True)
        original = self.intake.job_input

        async def observe_input(*args, **kwargs):
            verified = await original(*args, **kwargs)
            self.verified.append(verified)
            return verified

        self.intake.job_input = observe_input
        self.pace = AsyncMock(return_value=False)

    def api(self, *, intake=False):
        transport = _ApiTransport(self, intake=intake)
        api = ProviderAPI(SigningIdentity(ORIGIN, "credential:fixture", Ed25519PrivateKey.generate()),
                          transport, expected_topology="dev-local")
        if not intake:
            self.apis.append(api)
        return api

    def delivery(self):
        delivery = DeliveryClient(DeliveryEndpoint(ORIGIN, PROVIDER, Path("/tmp/fixture.sock")),
                                  exchange_seconds=1, retirement_seconds=1)
        delivery._transport = _DeliveryTransport(self)
        self.deliveries.append(delivery)
        return delivery

    async def run(self, job="job:one", content=b"ethanol in CDCl3", *, kind=KIND, created_at=CREATED):
        self.inputs[job] = content
        selection = DiscoveredJob(FeedInputFacts(job, INPUT_SCHEMA, "sha256:" + sha256(content).hexdigest(), len(content)), kind, created_at)
        return await run_selected_job(
            selection, lane=self.lane, intake_api=self.intake, new_attempt_api=self.api,
            new_delivery_client=self.delivery, claims=self.claims, retain_controller=self.controllers.append,
            status_board=self.status, forced_shutdown=self.forced, pace=self.pace,
        )


class LiveAttemptControllerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.scenario = _Scenario(self.directory.name)

    async def test_cancelled_observer_stops_pending_start_and_joins_owner(self):
        s = self.scenario
        s.pause_start = True
        observer = asyncio.create_task(s.run())
        try:
            await asyncio.wait_for(s.start_entered.wait(), 2)
            observer.cancel()
            await asyncio.wait_for(s.status.stop_event.wait(), 2)
            self.assertFalse(observer.done())
            observer.cancel()
        finally:
            s.release_start.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(observer, 2)
        self.assertEqual(len(s.apis[0]._transport.requests), 1)
        s.processor.sessions[0].prepare.assert_not_awaited()
        self.assertTrue(s.controllers[0].shutdown_ready)

    async def test_cancelled_observer_waits_for_selected_report_ack(self):
        s = self.scenario
        s.refuse_delivery = True
        s.delivery_refusal_status = 429
        with patch('provider_core.execution.random.uniform', return_value=.01):
            observer = asyncio.create_task(s.run())
            try:
                await asyncio.wait_for(s.delivery_entered.wait(), 2)
                observer.cancel()
                await asyncio.wait_for(s.status.stop_event.wait(), 2)
                self.assertFalse(observer.done())
                self.assertFalse(s.controllers[0].shutdown_ready)
                self.assertIn(s.controllers[0], s.claims.live_owners())
                self.assertNotIn('ack:job:one', s.order)
                s.refuse_delivery = False
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(observer, 2)
            finally:
                s.refuse_delivery = False
            self.assertEqual(s.order.count('ack:job:one'), 1)
            self.assertTrue(s.controllers[0].shutdown_ready)

    async def test_admission_stop_during_start_holds_late_ack_without_science(self):
        s = self.scenario
        s.pause_start = True
        s.pause_start_refuse = False
        task = asyncio.create_task(s.run())
        try:
            await asyncio.wait_for(s.start_entered.wait(), 2)
            s.status.stop_event.set()
        finally:
            s.release_start.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(len(s.apis[0]._transport.requests), 1)
        s.processor.sessions[0].prepare.assert_not_awaited()
        self.assertEqual(s.deliveries[0]._transport.requests, [])
        self.assertEqual(s.claims.live_owners(), (s.controllers[0],))

    async def test_selected_report_recovers_after_shutdown_window_without_false_failure(self):
        s = self.scenario
        s.refuse_delivery = True
        s.delivery_refusal_status = 429
        cutoff_observed = asyncio.Event()
        drivers = []

        async def operation(_pace):
            drivers.append(asyncio.current_task())
            self.assertEqual(await s.run(), SelectedJobDisposition.EXIT_SUCCESS)
            self.assertTrue(s.controllers[0].shutdown_ready)
            self.assertIn("ack:job:one", s.order)
            return 0

        async def force_close():
            s.forced.set()
            cutoff_observed.set()

        with patch("provider_core.execution.random.uniform", return_value=0.01):
            task = asyncio.create_task(run_with_shutdown_drain(
                operation, pace=s.pace, task_name="live-report-drain",
                status_board=s.status, shutdown_drain_timeout=0.02,
                force_close=force_close,
            ))
            try:
                await asyncio.wait_for(s.delivery_entered.wait(), 2)
                controller, = s.controllers
                s.status.stop_event.set()
                await asyncio.wait_for(cutoff_observed.wait(), 2)
                driver, = drivers
                self.assertFalse(driver.done())
                self.assertEqual(driver.cancelling(), 0)
                self.assertFalse(controller.shutdown_ready)
                s.refuse_delivery = False
                result = await asyncio.wait_for(asyncio.shield(task), 3)
            finally:
                s.refuse_delivery = False
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(result, 0)
        self.assertEqual(len(s.controllers), 1)
        self.assertTrue(controller.shutdown_ready)
        self.assertEqual(s.order.count("execute"), 1)
        requests = s.deliveries[0]._transport.requests
        self.assertGreaterEqual(len(requests), 2)
        self.assertTrue(all(request.content == requests[0].content for request in requests))
        self.assertEqual(s.order.count("ack:job:one"), 1)

    async def test_preflight_identity_reaches_real_session_and_exact_result_matches_intake_ack(self):
        s = self.scenario
        s.retry_delivery = True
        with self.assertLogs("magnet_provider.provider_event_logging", level="INFO") as logs:
            with patch("provider_core.execution.random.uniform", return_value=0.001):
                result = await s.run()
        self.assertEqual(result, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
        controller, = s.controllers
        self.assertIs(type(controller), AttemptController)
        self.assertIs(type(s.verified[0]), VerifiedJobInput)
        self.assertIs(s.processor.sessions[0].prepare.await_args.args[1], s.verified[0])
        self.assertEqual(s.order[:4], ["input:job:one", "ready", "start:job:one", "observe:job:one"])
        self.assertLess(s.order.index("prepare:job:one"), s.order.index("execute"))
        requests = s.deliveries[0]._transport.requests
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0].content, requests[1].content)
        self.assertEqual(b64decode(json.loads(requests[1].content)["canonical_result_base64"]), canonical_json_bytes({
            "job_ref": "job:one", "result_text": "configured result", "schema_id": RESULT_SCHEMA_ID,
        }))
        retry, = (message for message in logs.output if "provider_event='terminal_handoff_retry'" in message)
        self.assertNotIn("terminal_command_sha256", retry)
        self.assertNotIn("ethanol", "\n".join(logs.output))
        s.processor.sessions[0].retire.assert_awaited_once()
        self.assertTrue(controller.shutdown_ready)
        self.assertEqual(s.claims.live_owners(), ())

    async def test_shared_intake_full_then_lost_ack_retries_identical_handoff(self):
        from provider_core.api_config import ApiPublicationMaterial
        from provider_core.attempt_record import TerminalOperation
        from provider_core.adapters.nmr.v1.attempt_request import fail_body
        from provider_core.delivery_handoff import DeliveryHandoff
        from provider_core.delivery_store import DeliveryOutcome, DeliveryQueue, QueueLimits
        from provider_core.shared_delivery_client import SharedDeliveryClient
        from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
        from test_provider_process import _credential

        root = Path(self.directory.name)
        state, ipc = root / 'state', root / 'ipc'
        state.mkdir(mode=0o700)
        ipc.mkdir(mode=0o700)
        socket_path = ipc / 'outbox.sock'
        credential = _credential(Ed25519PrivateKey.generate(), provider_ref=PROVIDER,
                                 credential_ref='credential:run-fixture-ed25519')
        material = ApiPublicationMaterial(ORIGIN, 'run', 'dev-local', PROVIDER, 1, 1, credential, None)
        queue = DeliveryQueue(state, limits=QueueLimits(1, 8192, 1, 8192))
        old_attempt = 'execution_attempt:sha256:' + 'a' * 64
        old = DeliveryOutcome(ORIGIN, PROVIDER, 'job:older', old_attempt, TerminalOperation.FAIL,
                              fail_body(old_attempt, 'provider_interrupted', 'fixture'))
        queue.enqueue_handoff(DeliveryHandoff(old, material))
        full, accepted = asyncio.Event(), asyncio.Event()

        class LostAckInbox(SharedDeliveryInbox):
            def __init__(self):
                super().__init__(queue, SharedDeliverySocket(socket_path, None), request_seconds=2,
                                 on_accepted=lambda _item: accepted.set(), on_failure=lambda *_args: None)
                self.bodies, self.dropped = [], False

            async def _dispatch(self, endpoint, request, body):
                self.bodies.append(body)
                return await super()._dispatch(endpoint, request, body)

            async def _respond(self, connection, writer, status, document):
                if status == 429:
                    full.set()
                if status == 200 and not self.dropped:
                    self.dropped = True
                    writer.close()
                    await writer.wait_closed()
                    return
                await super()._respond(connection, writer, status, document)

        inbox = LostAckInbox()
        await inbox.start()
        s = self.scenario
        s.delivery = lambda: SharedDeliveryClient(DeliveryEndpoint(ORIGIN, PROVIDER, socket_path), material,
                                                   exchange_seconds=1, retirement_seconds=1)
        task = None
        try:
            with patch('provider_core.execution.random.uniform', return_value=.001):
                task = asyncio.create_task(s.run())
                await asyncio.wait_for(full.wait(), 2)
                self.assertFalse(s.controllers[0].shutdown_ready)
                queue.remove_published(old)
                await asyncio.wait_for(accepted.wait(), 2)
                result = await asyncio.wait_for(task, 5)
            self.assertEqual(SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL, result)
            self.assertGreaterEqual(len(inbox.bodies), 3)
            self.assertTrue(all(body == inbox.bodies[0] for body in inbox.bodies))
            retained = queue.next_pending_handoff(ORIGIN, PROVIDER)
            self.assertEqual(credential, retained.publication.credential_bytes)
            self.assertEqual(1, s.order.count('execute'))
            self.assertTrue(s.controllers[0].shutdown_ready)
        finally:
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await inbox.close()
            queue.close()

    async def test_nonretryable_start_responses_preserve_disposition_and_uncertainty(self):
        # These 404 and unrecognized 400 replies do not prove no domain change.
        # Their exact campaigns stay excluded after physical cleanup.
        cases = ((404, "resource_not_found", None, True),
                 (409, "job_provider_attempt_limit_reached", None, False),
                 (409, "job_attempt_limit_reached", None, False),
                 (409, "provider_attempt_key_conflict", "provider_attempt_key_conflict", False),
                 (400, "invalid_request", "provider_start_failed", True))
        for status, code, fatal, held in cases:
            with self.subTest(status=status, code=code), tempfile.TemporaryDirectory() as directory:
                s = _Scenario(directory)
                s.start_refusal = status, code
                if fatal is None:
                    result = await s.run()
                    self.assertIs(result, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                else:
                    with self.assertRaises(FatalRunError) as caught:
                        await s.run()
                    self.assertIn(fatal, str(caught.exception))
                    self.assertNotIn("PRIVATE_SERVER_DETAIL", str(caught.exception))
                self.assertEqual(len(s.apis[0]._transport.requests), 1)
                s.processor.sessions[0].prepare.assert_not_awaited()
                self.assertEqual(s.deliveries[0]._transport.requests, [])
                self.assertEqual(s.claims.live_owners(), (s.controllers[0],) if held else ())
                self.assertEqual(s.claims.owns_job(lane_scope(s.lane, ORIGIN), "job:one"), held)
                self.assertTrue(s.controllers[0].shutdown_ready)
                s.pace.assert_not_awaited()

    async def test_wrong_analysis_kind_or_generation_date_has_no_preflight_or_start_effects(self):
        for changes in ({"kind": "other_analysis"}, {"created_at": CREATED - timedelta(seconds=1)}):
            with self.subTest(changes=changes):
                result = await self.scenario.run(**changes)
                self.assertIs(result, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
                self.assertEqual(self.scenario.order, [])
                self.assertEqual(self.scenario.intake._transport.requests, [])
                self.assertEqual(self.scenario.controllers, [])
                self.assertEqual(self.scenario.processor.sessions, [])

    async def test_closed_job_remains_eligible_until_its_exact_result_handoff(self):
        s = self.scenario
        s.job_state = "closed"
        result = await s.run()
        self.assertIs(result, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
        self.assertTrue(s.processor.executed)
        self.assertEqual(len(s.deliveries[0]._transport.requests), 1)
        self.assertTrue(s.controllers[0].shutdown_ready)
        self.assertEqual(s.claims.live_owners(), ())

    async def test_held_job_does_not_block_next_selection_or_reuse_its_exchange_owners(self):
        s = self.scenario
        await s.run("job:a", b"   ")
        held, = s.controllers
        self.assertTrue(held.work_settled)
        self.assertTrue(s.claims.owns_job(lane_scope(s.lane, ORIGIN), "job:a"))
        await s.run("job:b")
        self.assertEqual(len(s.controllers), 2)
        self.assertIsNot(s.apis[0], s.apis[1])
        self.assertIsNot(s.deliveries[0], s.deliveries[1])
        self.assertEqual(len(s.deliveries[0]._transport.requests), 0)
        self.assertEqual(len(s.deliveries[1]._transport.requests), 1)
        self.assertEqual(s.claims.live_owners(), (held,))
        await s.run("job:a", b"   ")
        self.assertEqual(len(s.controllers), 2)
        self.assertEqual(s.order.count("input:job:a"), 1)

    async def test_legacy_active_and_terminal_replays_never_prepare_science(self):
        for state in ("in_progress", "succeeded"):
            with self.subTest(state=state):
                s = _Scenario(self.directory.name)
                s.replayed, s.start_state = True, state
                await s.run()
                session, = s.processor.sessions
                session.prepare.assert_not_awaited()
                session.execute.assert_not_awaited()
                session.retire.assert_awaited_once()
                self.assertEqual(len(s.apis[0]._transport.requests), 1)
                self.assertEqual(s.deliveries[0]._transport.requests, [])
                self.assertTrue(s.controllers[0].work_settled)
                self.assertEqual(bool(s.claims.live_owners()), state == "in_progress")

    async def test_typed_capacity_backpressure_performs_no_start_and_preserves_feed_progress(self):
        s = _Scenario(self.directory.name, claims=AttemptClaims.live(limits=LiveAttemptLimits(maximum_control_bytes=1)))
        result = await s.run()
        self.assertEqual(result, SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
        self.assertIs(type(s.controllers[0].last_failure.cause), LiveCapacityFull)
        self.assertEqual(s.apis[0]._transport.requests, [])
        s.processor.sessions[0].prepare.assert_not_awaited()
        s.pace.assert_awaited_once()
        self.assertEqual(s.claims.live_owners(), ())
        self.assertTrue(s.controllers[0].shutdown_ready)

    async def test_stop_during_start_wait_forbids_replay_but_executor_can_drain_until_forced(self):
        s = self.scenario
        s.pause_start = True
        task = asyncio.create_task(s.run())
        try:
            await asyncio.wait_for(s.start_entered.wait(), 2)
            s.status.stop_event.set()
        finally:
            s.release_start.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(len(s.apis[0]._transport.requests), 1)
        s.processor.sessions[0].prepare.assert_not_awaited()
        self.assertEqual(s.claims.live_owners(), (s.controllers[0],))
        for forced in (False, True):
            with self.subTest(forced=forced):
                s = _Scenario(self.directory.name)
                s.release_execute.clear()
                task = asyncio.create_task(s.run())
                try:
                    await asyncio.wait_for(s.execute_entered.wait(), 2)
                    self.assertIs(type(s.controllers[0].operation), AttemptExecutor)
                    s.status.stop_event.set()
                    if forced:
                        s.forced.set()
                finally:
                    s.release_execute.set()
                if forced:
                    with self.assertRaises(ControllerFailed):
                        await asyncio.wait_for(task, 2)
                    self.assertEqual(s.deliveries[0]._transport.requests, [])
                    self.assertFalse(s.controllers[0].shutdown_ready)
                    self.assertIn(s.controllers[0], s.claims.live_owners())
                else:
                    self.assertEqual(await asyncio.wait_for(task, 2), SelectedJobDisposition.EXIT_SUCCESS)
                    self.assertEqual(len(s.deliveries[0]._transport.requests), 1)
                    self.assertTrue(s.controllers[0].shutdown_ready)

    async def test_server_cancel_suppresses_returned_result(self):
        s = self.scenario
        s.cancel_after_result = True
        await s.run()
        s.processor.sessions[0].execute.assert_awaited_once()
        self.assertEqual(s.deliveries[0]._transport.requests, [])
        self.assertTrue(s.controllers[0].shutdown_ready)


if __name__ == "__main__":
    unittest.main()
