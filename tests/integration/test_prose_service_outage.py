"""Run Magnet's actual E02 lane through a local prose-service outage.

Discovery, START, progress and report acknowledgement use authored HTTP peers;
the language-model service is real local TLS. The E02 processor and session are
unchanged. A recording generation backend qualifies invocation and ownership,
not model weights, native worker processes or central Jobs API publication.
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from hashlib import sha256
import json
import httpx
from pathlib import Path
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.api import ProviderAPI
from provider_core.api_config import https_trust
from provider_core.chat import ChatEndpointSpec
from provider_core.delivery_client import DeliveryClient, DeliveryEndpoint
from provider_core.job_input import INPUT_SCHEMA
from provider_core.ownership import AttemptClaims, LiveAttemptLimits
from provider_core.signing import SigningIdentity

from magnet_provider.analysis_contract import AnalysisFailed, AnalysisFailurePolicy, AnalysisFailureRule
from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane_service import _admit_serially
from magnet_provider.interpreter import InterpreterUnavailable, InterpreterUnavailableReason
from magnet_provider.openai_chat_interpreter import OpenAIChatEndpointSpec, bind_openai_chat_endpoints
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_status import ProviderStatusBoard
from magnet_provider.provider_events import PROVIDER_EVENT_TYPES
from magnet_provider.provider_pacing import paced_wait
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02
from magnet_provider_bindings.e_02_ch_nmrexp.generation_backend import GenerationSucceeded

from prose_service_peer import ProseServicePeer
from test_live_attempt_controller import ORIGIN, PROVIDER, _ApiTransport, _DeliveryTransport, _Scenario, _response


class RecordingGeneration:
    def __init__(self):
        self.validated, self.generated = [], []
        self.closed = False

    async def ensure_ready(self):
        pass

    async def validate_model_input(self, *, client_input, report_condition):
        self.validated.append(client_input)
        return None

    async def generate(self, **request):
        self.generated.append(request)
        return GenerationSucceeded(b'{"candidates":[]}')

    async def aclose(self):
        self.closed = True


class LaneAPITransport(_ApiTransport):
    async def exchange(self, request, *, maximum_bytes, owner):
        if self.intake and request.url.path.endswith("/jobs"):
            self.requests.append(request)
            started = {item.removeprefix("start:") for item in self.scenario.order if item.startswith("start:")}
            return _response({
                "schema_id": "nmr.provider.jobs.list.response.v1",
                "analysis_kind_ref": e02.ANALYSIS_KIND_REF,
                "has_provider_execution_attempt": False,
                "jobs": [{
                    "job_ref": job, "analysis_kind_ref": e02.ANALYSIS_KIND_REF,
                    "input_schema_id": INPUT_SCHEMA,
                    "input_fingerprint": "sha256:" + sha256(content).hexdigest(),
                    "input_byte_length": len(content), "created_at": "2026-10-27T00:00:00Z",
                } for job, content in self.scenario.inputs.items() if job not in started][:10],
                "next_cursor": None,
            })
        if request.url.path.endswith("/start"):
            # Observe the SDK's service wait at the actual START mutation,
            # before the authored server accepts the request.
            self.scenario.start_times.append(monotonic())
            self.scenario.start_retry_seconds.append(
                self.scenario.processor._interpreter_endpoints.retry_seconds
            )
        response = await super().exchange(request, maximum_bytes=maximum_bytes, owner=owner)
        if request.url.path.endswith("/start"):
            document = json.loads(response.body)
            document["analysis_kind_ref"] = e02.ANALYSIS_KIND_REF
            return _response(document)
        return response


class _PostTerminalStatusBoard(ProviderStatusBoard):
    """Test-only observation after a settled SDK Attempt, never at relay ACK."""

    __slots__ = ("_on_terminal",)

    def __init__(self, path, implementation_refs, stop_event, *, on_terminal):
        super().__init__(path, implementation_refs, stop_event)
        self._on_terminal = on_terminal

    def revalidate_processor_after_terminal(self, implementation_ref, /):
        super().revalidate_processor_after_terminal(implementation_ref)
        self._on_terminal(implementation_ref)


class LocalReportTransport(_DeliveryTransport):
    async def exchange(self, request, *, maximum_bytes, owner):
        response = await super().exchange(request, maximum_bytes=maximum_bytes, owner=owner)
        if response.status == 200:
            self.scenario.accepted_terminal_operations.append(request.url.path.split("/")[-2])
        return response


class LaneScenario(_Scenario):
    def __init__(self, directory, endpoints, backlog, *, drain_all=False,
                 on_terminal_settled=None):
        super().__init__(directory, claims=AttemptClaims.live(limits=LiveAttemptLimits(1, 131072, 2097152)))
        self.drain_all = drain_all
        self.on_terminal_settled = on_terminal_settled
        self.accepted_terminal_operations = []
        self.settled_reports = 0
        # The SDK accepts relay delivery before the controller releases the
        # original claim. Stop a test lane only after that actual settlement.
        previous_status = self.status

        def after_terminal(implementation_ref):
            if implementation_ref != self.lane.identity.implementation_ref:
                raise AssertionError("Post-terminal observer received a foreign lane.")
            index = self.settled_reports
            if len(self.accepted_terminal_operations) != index + 1 or len(self.controllers) <= index:
                raise AssertionError("Terminal revalidation did not match one acknowledged original Attempt.")
            controller = self.controllers[index]
            if not controller.shutdown_ready or controller in self.claims.live_owners():
                raise AssertionError("Terminal revalidation occurred before the SDK claim settled.")
            self.settled_reports += 1
            if self.on_terminal_settled is not None:
                self.on_terminal_settled(self)
            if (self.drain_all and self.settled_reports == len(self.inputs)
                    or not self.drain_all and self.accepted_terminal_operations[index] == "complete"):
                self.status.stop_event.set()

        self.status = _PostTerminalStatusBoard(
            previous_status.path, previous_status.implementation_refs,
            previous_status.stop_event, on_terminal=after_terminal,
        )
        self.start_times = []
        self.start_retry_seconds = []
        self.backend = RecordingGeneration()
        self.processor = e02.AnalysisProcessor(interpreter_endpoints=endpoints,
            # A Job must have time to start the real supervised HTTPS child and
            # receive the first 503. The peer, not a sub-second Job timeout,
            # defines the outage; request timestamps still verify backoff.
            interpretation_timeout_seconds=3, generation_backend=self.backend)
        failure_policy = AnalysisFailurePolicy((AnalysisFailureRule("interpretation_exhausted",
            AnalysisFailed("interpretation_failed", "Interpretation could not be completed.")),))
        authority = replace(self.lane.authority,
            generation=replace(self.lane.authority.generation, analysis_kind_ref=e02.ANALYSIS_KIND_REF),
            result_schema_id=e02.RESULT_SCHEMA_ID, maximum_result_bytes=e02.MAX_RESULT_BYTES,
            failure_policy=failure_policy)
        implementation = replace(self.lane.configured.implementation,
            identity=AnalysisImplementationIdentity("fixture", e02.ANALYSIS_KIND_REF),
            result_schema_id=e02.RESULT_SCHEMA_ID, maximum_result_bytes=e02.MAX_RESULT_BYTES,
            parse_failure_policy=lambda _: failure_policy)
        self.lane = replace(self.lane, authority=authority, processor=self.processor,
            configured=replace(self.lane.configured, implementation=implementation,
                policy=replace(self.lane.configured.policy, operational_poll_interval_seconds=0.02)))
        self.inputs.update({f"job:outage-{number:04d}": b"Ethanol formula and proton and carbon spectra."
                            for number in range(backlog)})

    def api(self, *, intake=False):
        transport = LaneAPITransport(self, intake=intake)
        api = ProviderAPI(SigningIdentity(ORIGIN, "credential:fixture", Ed25519PrivateKey.generate()),
            transport, expected_topology="dev-local")
        if not intake:
            self.apis.append(api)
        return api

    def delivery(self):
        delivery = DeliveryClient(DeliveryEndpoint(ORIGIN, PROVIDER, Path("/tmp/fixture.sock")),
            exchange_seconds=1, retirement_seconds=1)
        delivery._transport = LocalReportTransport(self)
        self.deliveries.append(delivery)
        return delivery

    async def run_lane(self):
        return await _admit_serially(lane=self.lane, intake_api=self.intake,
            new_attempt_api=self.api, new_delivery_client=self.delivery, claims=self.claims,
            retain_controller=self.controllers.append, status_board=self.status,
            forced_shutdown=self.forced, pace=paced_wait)


def interpretation_reply():
    peak = {"integral": 1.0, "j_vals": [], "multiplicity": "s", "shift_hi": 1.0, "shift_lo": 1.0}
    spectrum = {"mhz": 400.0, "peaks": [peak], "solvent": "CDCl3"}
    value = {
        "atom_inventory": [
            {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2},
            {"atomic_number": 8, "isotope": 0, "formal_charge": 0, "count": 1},
        ],
        "nmr": {"1H": spectrum, "13C": {**spectrum, "mhz": 100.0}},
    }
    return json.dumps({"choices": [{"message": {"role": "assistant", "tool_calls": [{
        "id": "interpretation", "type": "function", "function": {"name": "submit_interpretation",
            "arguments": json.dumps({"value": value, "verbosity": "medium"})},
    }]}, "finish_reason": "tool_calls"}]}).encode()


async def _require_observation(signal, lane, *, timeout, describe):
    """Fail at the missing boundary, not later at an unrelated recovery wait."""
    observing = asyncio.create_task(signal.wait())
    try:
        done, _ = await asyncio.wait(
            (observing, lane), timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
        )
        if observing in done:
            return
        if lane in done:
            raise AssertionError(f"{describe()}; lane exited before the observation: {lane.result()!r}")
        raise AssertionError(f"{describe()}; lane is still running after {timeout} seconds")
    finally:
        observing.cancel()
        await asyncio.gather(observing, return_exceptions=True)


class ProseServiceOutageTests(unittest.IsolatedAsyncioTestCase):
    async def test_e02_repairs_envelope_before_scientific_admission(self):
        requests = []
        before_valid = []
        original_construct = e02.InterpretationCapability.construct_interpretation

        def reply(body):
            requests.append(json.loads(body))
            if len(requests) == 1:
                document = json.loads(interpretation_reply())
                call = document["choices"][0]["message"]["tool_calls"][0]["function"]
                arguments = json.loads(call["arguments"])
                del arguments["verbosity"]
                call["arguments"] = json.dumps(arguments)
                return 200, (), json.dumps(document).encode()
            before_valid.append((construct.call_count, len(scenario.backend.validated), len(scenario.backend.generated)))
            return 200, (), interpretation_reply()

        async with ProseServicePeer(reply) as peer:
            endpoints = bind_openai_chat_endpoints((OpenAIChatEndpointSpec(
                endpoint=ChatEndpointSpec(configuration_id="prose-test", model="local-prose-test-model",
                    url=peer.url, api_key="fixture-key", reasoning_effort=None),
                trust=https_trust(peer.ca, label="Magnet prose test service")),),
                submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
                submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION)
            with tempfile.TemporaryDirectory() as directory:
                scenario = LaneScenario(directory, endpoints, 1)
                scenario.processor._interpretation_timeout_seconds = 8
                with patch.object(e02.InterpretationCapability, "construct_interpretation",
                                  autospec=True, side_effect=original_construct) as construct:
                    try:
                        self.assertEqual(0, await asyncio.wait_for(scenario.run_lane(), 15))
                    finally:
                        await endpoints.retire()
                self.assertEqual(2, len(requests))
                self.assertEqual([(0, 0, 0)], before_valid)
                self.assertEqual(1, construct.call_count)
                self.assertEqual(1, len(scenario.backend.validated))
                self.assertEqual(1, len(scenario.backend.generated))
                self.assertEqual(["complete"], scenario.accepted_terminal_operations)
                self.assertEqual(requests[0]["tools"], requests[1]["tools"])
                tool = next(item["function"] for item in requests[0]["tools"]
                            if item["function"]["name"] == "submit_interpretation")
                self.assertEqual({"value", "verbosity"}, set(tool["parameters"]["required"]))
                self.assertIs(tool["parameters"]["additionalProperties"], False)
                self.assertIn("verbosity missing", json.dumps(requests[1]["messages"]))

    async def test_relay_ack_is_not_a_settled_sdk_attempt(self):
        """The response transport cannot own a post-controller completion."""
        with tempfile.TemporaryDirectory() as directory:
            scenario = LaneScenario(
                directory, SimpleNamespace(retry_seconds=0), 1, drain_all=True,
            )
            job, = scenario.inputs
            delivery = scenario.delivery()
            request = httpx.Request(
                "POST",
                "https://relay.example.test/fail/execution_attempt:sha256:" + "a" * 64,
                headers={"NMR-Job-Ref": job}, content=b'{"failure_code":"interpretation_failed"}',
            )
            accepted = await delivery._transport.exchange(
                request, maximum_bytes=65536, owner=delivery,
            )
            self.assertEqual(accepted.status, 200)
            self.assertEqual(scenario.accepted_terminal_operations, ["fail"])
            self.assertEqual(scenario.order.count("ack:" + job), 1)
            self.assertEqual(scenario.settled_reports, 0)
            self.assertFalse(
                scenario.status.stop_event.is_set(),
                "Relay ACK must not announce SDK claim retirement or stop the provider",
            )

            # Only a later, separately observed SDK settlement permits stop.
            # The live integration cases exercise this with real controllers.
            scenario.controllers.append(SimpleNamespace(shutdown_ready=True))
            scenario.status.revalidate_processor_after_terminal("fixture")
            self.assertEqual(scenario.settled_reports, 1)
            self.assertTrue(scenario.status.stop_event.is_set())

    async def test_lane_recovers_within_original_interpretation_without_a_command(self):
        for backlog in (80, 800):
            with self.subTest(backlog=backlog):
                await self._run_outage(backlog)

    async def test_restored_service_drains_every_original_job_in_a_finite_backlog(self):
        await self._run_outage(8, drain_all=True)

    async def test_exhausted_prose_service_wait_stops_before_the_next_job(self):
        """Require a live SDK cooldown after the parent reports the 503."""
        restored, received_status = asyncio.Event(), asyncio.Event()

        def reply(_body):
            if not restored.is_set():
                # Leave an observable cooldown after the original Job's
                # three-second interpretation deadline has expired.
                return 503, ((b"retry-after", b"5"),), b'{"error":"Temporarily unavailable"}'
            return 200, (), interpretation_reply()

        async with ProseServicePeer(reply) as peer:
            endpoints = bind_openai_chat_endpoints((OpenAIChatEndpointSpec(
                endpoint=ChatEndpointSpec(configuration_id="prose-test", model="local-prose-test-model",
                    url=peer.url, api_key="fixture-key", reasoning_effort=None),
                trust=https_trust(peer.ca, label="Magnet prose test service")),),
                submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
                submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION)
            with tempfile.TemporaryDirectory() as directory:
                scenario = LaneScenario(directory, endpoints, 8)
                events = []
                cooldowns_at_refusal = []

                def report(message):
                    events.append(message)
                    # Sample the SDK cooldown when the parent classifies the
                    # refusal, not whenever the test coroutine gets scheduled.
                    if "failure_reason='http_status'" in message:
                        cooldowns_at_refusal.append(endpoints.retry_seconds)
                        received_status.set()

                with patch("magnet_provider.provider_event_logging.ProviderEventLogging.load",
                           return_value=ProviderEventLogging(_destinations={
                               event: report for event in PROVIDER_EVENT_TYPES})):
                    run = asyncio.create_task(scenario.run_lane())
                    try:
                        await _require_observation(received_status, run, timeout=6,
                            describe=lambda: f"HTTP 503 not classified; requests={len(peer.requests)}, events={events!r}")
                        self.assertGreater(cooldowns_at_refusal[0], 0.3,
                            "The parent classified HTTP 503 without retaining the service cooldown")
                        self.assertEqual(1, await asyncio.wait_for(asyncio.shield(run), 12), repr(events))
                        controller, = scenario.controllers
                        original = controller.last_failure.cause.cause
                        self.assertIsInstance(original, InterpreterUnavailable)
                        self.assertIs(original.reason, InterpreterUnavailableReason.ENDPOINTS_EXHAUSTED)
                        self.assertIsNotNone(original.__cause__)
                        self.assertEqual([0.0], scenario.start_retry_seconds)
                        self.assertEqual(0, len(scenario.backend.validated))
                        self.assertEqual(0, len(scenario.backend.generated))
                        self.assertEqual([], scenario.accepted_terminal_operations)
                        self.assertEqual(0, scenario.settled_reports)
                        self.assertEqual([], scenario.deliveries[0]._transport.requests)
                        self.assertEqual(set(), endpoints._interpretations)
                        self.assertFalse(scenario.backend.closed)
                        self.assertEqual((controller,), scenario.claims.live_owners())
                        self.assertTrue(controller.shutdown_ready)
                    finally:
                        restored.set()
                        scenario.status.stop_event.set()
                        await asyncio.wait_for(asyncio.gather(run, return_exceptions=True), 3)
                        await endpoints.retire()

    async def test_blocked_model_exchange_does_not_block_a_healthy_lane(self):
        """The supervised SDK request waits independently of another lane's work."""
        release_stalled_reply = asyncio.Event()

        async def stalled_reply(_body):
            await release_stalled_reply.wait()
            return 200, (), interpretation_reply()

        def bind(peer, configuration_id):
            return bind_openai_chat_endpoints((OpenAIChatEndpointSpec(
                endpoint=ChatEndpointSpec(
                    configuration_id=configuration_id, model="local-prose-test-model",
                    url=peer.url, api_key="fixture-key", reasoning_effort=None,
                ),
                trust=https_trust(peer.ca, label="Magnet independent prose test service"),
            ),),
                submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
                submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION)

        async with ProseServicePeer(stalled_reply) as stalled_peer, ProseServicePeer(
            lambda _body: (200, (), interpretation_reply())
        ) as healthy_peer:
            stalled_endpoints = bind(stalled_peer, "stalled")
            healthy_endpoints = bind(healthy_peer, "healthy")
            with tempfile.TemporaryDirectory() as directory:
                stalled_dir = Path(directory) / "stalled"
                healthy_dir = Path(directory) / "healthy"
                stalled_dir.mkdir()
                healthy_dir.mkdir()
                stalled = LaneScenario(stalled_dir, stalled_endpoints, 1, drain_all=True)
                healthy = LaneScenario(healthy_dir, healthy_endpoints, 1, drain_all=True)
                stalled.processor._interpretation_timeout_seconds = 15
                healthy.processor._interpretation_timeout_seconds = 5
                healthy.inputs = {"job:healthy": next(iter(healthy.inputs.values()))}
                waiting = asyncio.create_task(stalled.run_lane())
                running = None
                try:
                    await _require_observation(stalled_peer.received, waiting, timeout=6,
                        describe=lambda: f"Stalled HTTPS service was never contacted; starts={stalled.order!r}")
                    running = asyncio.create_task(healthy.run_lane())
                    self.assertEqual(0, await asyncio.wait_for(asyncio.shield(running), 9))
                    self.assertFalse(waiting.done(), "A stalled model should retain only its own lane")
                    self.assertEqual(1, len(healthy.backend.generated))
                    self.assertEqual(0, len(stalled.backend.generated))
                    self.assertEqual(1, len(healthy_peer.requests))
                    self.assertEqual(["ack:job:healthy"],
                                     [event for event in healthy.order if event.startswith("ack:")])
                    self.assertEqual((), healthy.claims.live_owners())
                    self.assertTrue(all(owner.shutdown_ready for owner in healthy.controllers))
                    release_stalled_reply.set()
                    self.assertEqual(0, await asyncio.wait_for(asyncio.shield(waiting), 9))
                    self.assertEqual(1, len(stalled.backend.generated))
                    self.assertEqual((), stalled.claims.live_owners())
                    self.assertTrue(all(owner.shutdown_ready for owner in stalled.controllers))
                finally:
                    release_stalled_reply.set()
                    stalled.status.stop_event.set()
                    healthy.status.stop_event.set()
                    tasks = [waiting]
                    if running is not None:
                        tasks.append(running)
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)
                    await stalled_endpoints.retire()
                    await healthy_endpoints.retire()

    async def _run_outage(self, backlog, *, drain_all=False):
        retry_after_seconds = 1
        restored, progress = asyncio.Event(), asyncio.Event()
        restored_at = None

        def reply(body):
            nonlocal restored_at
            self.assertEqual("local-prose-test-model", json.loads(body)["model"])
            if not restored.is_set():
                # Choose the first refusal before restoring the peer. The
                # original interpretation must honor Retry-After and recover
                # within its own bounded HTTP campaign.
                restored_at = monotonic()
                restored.set()
                return 503, ((b"retry-after", b"1"),), b'{"error":"Temporarily unavailable"}'
            return 200, (), interpretation_reply()

        async with ProseServicePeer(reply) as peer:
            endpoints = bind_openai_chat_endpoints((OpenAIChatEndpointSpec(
                endpoint=ChatEndpointSpec(configuration_id="prose-test", model="local-prose-test-model",
                    url=peer.url, api_key="fixture-key", reasoning_effort=None),
                trust=https_trust(peer.ca, label="Magnet prose test service")),),
                submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
                submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
                report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION)
            with tempfile.TemporaryDirectory() as directory:
                events = []

                def on_terminal_settled(_scenario):
                    progress.set()

                scenario = LaneScenario(directory, endpoints, backlog, drain_all=drain_all,
                    on_terminal_settled=on_terminal_settled)
                scenario.processor._interpretation_timeout_seconds = 8

                with patch("magnet_provider.provider_event_logging.ProviderEventLogging.load",
                           return_value=ProviderEventLogging(_destinations={
                               event: events.append for event in PROVIDER_EVENT_TYPES})):
                    run = asyncio.create_task(scenario.run_lane())
                    try:
                        await _require_observation(restored, run, timeout=16,
                            describe=lambda: (
                                "The original Attempt never reached the HTTPS refusal; "
                                f"backlog={backlog}, settled={scenario.settled_reports}, "
                                f"requests={len(peer.requests)}, starts={len(scenario.controllers)}, "
                                f"events={events!r}"
                            ))
                        # A finite backlog can take longer than one global
                        # timeout with real HTTPS children. Require bounded
                        # progress from each original terminal settlement.
                        while not run.done():
                            previous = scenario.settled_reports
                            progress.clear()
                            await _require_observation(progress, run, timeout=12,
                                describe=lambda: (
                                    "Lane made no terminal-settlement progress after restoration; "
                                    f"backlog={backlog}, settled={scenario.settled_reports}, "
                                    f"requests={len(peer.requests)}, starts={len(scenario.controllers)}, "
                                    f"live_claims={len(scenario.claims.live_owners())}, "
                                    f"events={events!r}"
                                ))
                            if not run.done():
                                self.assertGreater(scenario.settled_reports, previous)
                        outcome = await run
                        self.assertEqual(0, outcome, repr(events))
                        self.assertEqual(len(scenario.controllers) + 1, len(peer.requests))
                        self.assertEqual(len(scenario.controllers), scenario.settled_reports)
                        self.assertEqual(set(), endpoints._interpretations)
                        evidence = json.dumps({
                            "backlog": backlog,
                            "started_jobs": len(scenario.controllers),
                            "settled_jobs": scenario.settled_reports,
                            "request_seconds": [request.received_at - peer.requests[0].received_at
                                                for request in peer.requests],
                            "restored_seconds": restored_at - peer.requests[0].received_at,
                        })
                        self.assertGreater(len(peer.requests), 1)
                        for earlier, later in zip(peer.requests, peer.requests[1:]):
                            if earlier.received_at < restored_at:
                                self.assertGreaterEqual(later.received_at - earlier.received_at,
                                    retry_after_seconds - 0.02,
                                    "The original interpretation bypassed the prose service's Retry-After: " + evidence)
                        outage_requests = sum(request.received_at < restored_at for request in peer.requests)
                        outage_starts = sum(started < restored_at for started in scenario.start_times)
                        self.assertEqual([0.0] * len(scenario.start_retry_seconds),
                                         scenario.start_retry_seconds,
                                         "START occurred while a previously refused prose service still asked to wait: " + evidence)
                        self.assertEqual(1, outage_starts, evidence)
                        self.assertEqual(1, outage_requests, evidence)
                        self.assertEqual(["complete"] * len(scenario.controllers),
                                         scenario.accepted_terminal_operations, evidence)
                        self.assertTrue(any(request.received_at >= restored_at for request in peer.requests),
                            "No model request followed service restoration: " + evidence)
                        if drain_all:
                            self.assertEqual(backlog, len(scenario.controllers))
                            reports = [request for delivery in scenario.deliveries
                                       for request in delivery._transport.requests]
                            self.assertEqual(backlog, len(reports))
                            self.assertEqual(set(scenario.inputs),
                                             {request.headers["NMR-Job-Ref"] for request in reports})
                            successful = [request for request in reports if "/complete/" in request.url.path]
                            self.assertEqual(backlog, len(successful))
                            self.assertEqual(len(successful), len(scenario.backend.validated))
                            self.assertEqual(len(successful), len(scenario.backend.generated))
                            self.assertEqual(len(successful), len({request["provider_attempt_key"]
                                                                  for request in scenario.backend.generated}))
                            for admitted, generated in zip(scenario.backend.validated,
                                                           scenario.backend.generated, strict=True):
                                self.assertIs(admitted, generated["client_input"])
                        else:
                            self.assertEqual(1, len(scenario.controllers))
                            self.assertEqual(1, len(scenario.backend.validated))
                            self.assertEqual(1, len(scenario.backend.generated))
                            self.assertIs(scenario.backend.validated[0], scenario.backend.generated[0]["client_input"])
                        self.assertFalse(scenario.backend.closed)
                        starts = [item for item in scenario.order if item.startswith("start:")]
                        acknowledgements = [item for item in scenario.order if item.startswith("ack:")]
                        self.assertEqual(len(starts), len(acknowledgements))
                        self.assertEqual({item.removeprefix("start:") for item in starts},
                                         {item.removeprefix("ack:") for item in acknowledgements})
                        self.assertEqual(len(starts), len(set(starts)))
                        if drain_all:
                            self.assertEqual(set(scenario.inputs), {item.removeprefix("start:") for item in starts})
                        self.assertEqual((), scenario.claims.live_owners())
                        self.assertTrue(all(controller.shutdown_ready for controller in scenario.controllers))
                        self.assertTrue(any("failure_reason='http_status'" in event for event in events),
                                        "The outage must include a parent-classified HTTP refusal: " + repr(events))
                    finally:
                        # A failing observation must not leave the peer in its
                        # outage state or skip SDK retirement if draining fails.
                        restored.set()
                        scenario.status.stop_event.set()
                        try:
                            await asyncio.wait_for(
                                asyncio.gather(run, return_exceptions=True), 12)
                        finally:
                            await endpoints.retire()
