"""Require an unretired SDK HTTP child to hold only its original analysis lane.

The real provider-core Interpreter, AttemptController, feed and delivery
owners are retained. A scripted transport substitutes for the supervised
HTTP child so its exit can be withheld beyond the normal retirement cap.
No scientific backend or model transport is repeated to repair that exit.
"""

import asyncio
from dataclasses import replace
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import patch

from provider_core.chat import ChatEndpoint, ChatEndpointSpec
from provider_core.delivery_client import DeliveryClient, DeliveryEndpoint
from provider_core.ownership import AttemptClaims, LiveAttemptLimits
from provider_core.transport import HttpResponse
from provider_core.transport_errors import ExchangeFailed

from magnet_provider.analysis_implementation import AnalysisImplementationIdentity
from magnet_provider.analysis_lane_service import _admit_serially
from magnet_provider.openai_chat_interpreter import OpenAIChatEndpointSpec, bind_openai_chat_endpoints
from magnet_provider.provider_pacing import paced_wait
from magnet_provider.provider_status import ProviderStatusBoard, ProviderHoldStatus
from magnet_provider.provider_supervision import run_process_operations
from magnet_provider_bindings.e_02_ch_nmrexp import processor as e02

from test_live_attempt_controller import ORIGIN, PROVIDER, _DeliveryTransport
from test_prose_service_outage import LaneScenario, _require_observation, interpretation_reply


class _ChildState:
    def __init__(self):
        self.entered = asyncio.Event()
        self.exited = asyncio.Event()


class _ScriptedChildTransport:
    """Model a single owned HTTP child that can exit after its initial refusal."""

    def __init__(self, *, delayed_exit, state):
        self.delayed_exit = delayed_exit
        self.state = state
        self.owner = None
        self.last_failure = None

    @property
    def retirement_confirmed(self):
        return not self.delayed_exit or self.state.exited.is_set()

    async def exchange_decoded(self, request, *, maximum_bytes, error_maximum_bytes, owner, not_after):
        if self.owner is not None:
            raise AssertionError("One SDK HTTP child attempted a second exchange")
        self.owner = owner
        if not self.delayed_exit:
            return HttpResponse(200, (), interpretation_reply())
        self.last_failure = ExchangeFailed(
            "The scripted model child exceeded its original deadline.",
            primary=TimeoutError("The original model request timed out."),
        )
        # This describes an owned exit pending beyond the fixed cleanup grace.
        self.last_failure.cleanup_failures = (TimeoutError("Original child exit pending."),)
        self.state.entered.set()
        raise self.last_failure

    async def retire(self, *, owner):
        if owner is not self.owner:
            raise AssertionError("Interpreter retirement changed HTTP child owner")
        if not self.retirement_confirmed:
            raise self.last_failure
        if self.last_failure is not None:
            self.last_failure.cleanup_failures = ()


class _Factory:
    state = None
    requests = {}

    def __init__(self, *, spec, trust, request_bytes, response_bytes,
                 retirement_seconds, proxy_socket=None, error_response_bytes=None):
        self.spec = spec
        self.request_bytes = request_bytes
        self.response_bytes = response_bytes
        self.error_response_bytes = error_response_bytes
        self.context_bytes = request_bytes - 8192

    def __call__(self, *, exchange_seconds, connect_seconds):
        count = self.requests.get(self.spec.configuration_id, 0)
        self.requests[self.spec.configuration_id] = count + 1
        held = self.spec.configuration_id == "faulted" and count == 0
        transport = _ScriptedChildTransport(delayed_exit=held, state=self.state)
        return ChatEndpoint(self.spec, transport=transport,
            request_bytes=self.request_bytes, response_bytes=self.response_bytes,
            error_response_bytes=self.error_response_bytes)


class _Delivery(_DeliveryTransport):
    async def exchange(self, request, *, maximum_bytes, owner):
        scenario = self.scenario
        if scenario.pause_first_handoff and "/fail/" in request.url.path:
            scenario.report_entered.set()
            await scenario.report_release.wait()
        # This confirms relay intake only, not SDK controller/claim retirement.
        # The all-reports-settled signal belongs to the post-terminal status owner.
        return await super().exchange(request, maximum_bytes=maximum_bytes, owner=owner)


class _Lane(LaneScenario):
    def __init__(self, directory, endpoints, jobs):
        super().__init__(directory, endpoints, len(jobs), drain_all=True)
        self.inputs = {job: b"Reviewed proton and carbon spectra." for job in jobs}
        self.all_reports_settled = asyncio.Event()
        self.settled_reports = 0
        self.pause_first_handoff = False
        self.report_entered = asyncio.Event()
        self.report_release = asyncio.Event()

    def delivery(self):
        delivery = DeliveryClient(
            DeliveryEndpoint(ORIGIN, PROVIDER, Path("/tmp/fixture.sock")),
            exchange_seconds=1, retirement_seconds=1,
        )
        delivery._transport = _Delivery(self)
        self.deliveries.append(delivery)
        return delivery


class _SettlementStatusBoard(ProviderStatusBoard):
    """Observe a Job only after its actual SDK controller has settled.

    The delivery transport's ACK precedes the SDK's claim release. Treating
    that ACK as a completed Job races the original controller's finalizer.
    The production post-terminal revalidation is after the same selected
    controller has completed its original report and released its claim.
    """

    def __init__(self, path, implementation_refs, stop_event, *, lanes):
        super().__init__(path, implementation_refs, stop_event)
        self._lanes = lanes

    def revalidate_processor_after_terminal(self, implementation_ref, /):
        lane = self._lanes[implementation_ref]
        index = lane.settled_reports
        acknowledgements = tuple(
            item for item in lane.order if item.startswith("ack:")
        )
        if index >= len(lane.inputs) or len(acknowledgements) != index + 1:
            raise AssertionError(
                f"Unexpected terminal revalidation for {implementation_ref}: "
                f"settled={index}, acknowledged={acknowledgements!r}"
            )
        if len(lane.controllers) <= index:
            raise AssertionError("Terminal revalidation has no original controller.")
        controller = lane.controllers[index]
        if not controller.shutdown_ready or controller in lane.claims.live_owners():
            raise AssertionError(
                f"Terminal revalidation preceded controller retirement in {implementation_ref}."
            )
        super().revalidate_processor_after_terminal(implementation_ref)
        lane.settled_reports += 1
        if lane.settled_reports == len(lane.inputs):
            lane.all_reports_settled.set()


def _endpoints(label):
    spec = OpenAIChatEndpointSpec(
        endpoint=ChatEndpointSpec(
            configuration_id=label, model="local-fixture", url="https://example.test/chat/completions",
            api_key="fixture-only", reasoning_effort=None,
        ),
        trust=ssl.create_default_context(),
    )
    return bind_openai_chat_endpoints(
        (spec,),
        submit_interpretation_description=e02.SUBMIT_INTERPRETATION_DESCRIPTION,
        submit_interpretation_value_schema=e02.SUBMIT_INTERPRETATION_VALUE_SCHEMA,
        report_interpretation_problem_description=e02.REPORT_INTERPRETATION_PROBLEM_DESCRIPTION,
    )


async def _wait_for_status(path, expected):
    while not path.exists() or path.read_text() != expected:
        await asyncio.sleep(0.02)


class InterpreterChildLaneIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_late_child_exit_recovers_original_attempt_without_blocking_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "faulted").mkdir()
            (root / "healthy").mkdir()
            state = _ChildState()
            _Factory.state, _Factory.requests = state, {}
            with patch("provider_core.chat.ChatEndpointFactory", _Factory):
                faulted_endpoints, healthy_endpoints = _endpoints("faulted"), _endpoints("healthy")
            faulted = _Lane(root / "faulted", faulted_endpoints, ("job:fault", "job:resumed"))
            healthy = _Lane(root / "healthy", healthy_endpoints,
                            ("job:healthy-first", "job:healthy-next"))
            faulted.pause_first_handoff = True
            # Match provider_process.py: each lane has two live reservations,
            # and each reservation consumes both 128 KiB of control capacity
            # and up to 2 MiB of pending terminal-report capacity.
            # A held first lane must not exhaust the healthy sibling's budget.
            maximum_attempts = 2 * len((faulted, healthy))
            claims = AttemptClaims.live(limits=LiveAttemptLimits(
                maximum_attempts=maximum_attempts,
                maximum_control_bytes=maximum_attempts * 131072,
                maximum_pending_terminal_bytes=maximum_attempts * 2097152,
            ))
            faulted.claims = healthy.claims = claims
            stop = asyncio.Event()
            board = _SettlementStatusBoard(
                root / "status", ("faulted", "healthy"), stop,
                lanes={"faulted": faulted, "healthy": healthy},
            )
            for label, scenario in (("faulted", faulted), ("healthy", healthy)):
                scenario.status = board
                identity = AnalysisImplementationIdentity(label, scenario.processor.analysis_kind_ref)
                scenario.lane = replace(scenario.lane,
                    configured=replace(scenario.lane.configured,
                        implementation=replace(scenario.lane.configured.implementation, identity=identity)))

            def serve(scenario):
                async def work(pacer):
                    return await _admit_serially(
                        lane=scenario.lane, intake_api=scenario.intake,
                        new_attempt_api=scenario.api, new_delivery_client=scenario.delivery,
                        claims=scenario.claims, retain_controller=scenario.controllers.append,
                        status_board=board, forced_shutdown=scenario.forced, pace=pacer,
                    )
                return work

            lane_tasks = (
                ("faulted", serve(faulted)),
                ("healthy", serve(healthy)),
            )
            group = asyncio.create_task(run_process_operations(
                paced_wait, operations=lane_tasks, stop_event=stop,
            ))
            try:
                await asyncio.wait_for(state.entered.wait(), 6)
                await asyncio.wait_for(
                    _wait_for_status(root / "status", "unready:interpreter_retirement\n"), 6,
                )
                await _require_observation(
                    healthy.all_reports_settled, group, timeout=6,
                    describe=lambda: (
                        f"Healthy sibling did not deliver its original two Jobs; "
                        f"order={healthy.order!r}, generated={len(healthy.backend.generated)}, "
                        f"controllers={len(healthy.controllers)}, "
                        f"faulted_controllers={len(faulted.controllers)}, "
                        f"live_claims={len(claims.live_owners())}, stop={stop.is_set()}"
                    ),
                )
                self.assertFalse(group.done(), "Unretired interpreter stopped sibling service")
                self.assertFalse(stop.is_set())
                self.assertEqual(len(faulted.controllers), 1)
                self.assertEqual(["start:job:fault"],
                                 [item for item in faulted.order if item.startswith("start:")])
                self.assertEqual(2, len(healthy.backend.generated))
                self.assertEqual([], faulted.backend.generated)
                self.assertIn(faulted.controllers[0], claims.live_owners(),
                    "The original faulted Attempt must retain its claim while sibling reports settle")
                self.assertFalse(faulted.controllers[0].work_settled)
                self.assertEqual("unready:interpreter_retirement\n", (root / "status").read_text())
                state.exited.set()
                await _require_observation(
                    faulted.report_entered, group, timeout=6,
                    describe=lambda: (
                        f"Original faulted Attempt did not offer its failure for delivery; "
                        f"order={faulted.order!r}, controllers={len(faulted.controllers)}, "
                        f"live_claims={len(claims.live_owners())}, stop={stop.is_set()}"
                    ),
                )
                self.assertEqual(1, len(faulted.controllers))
                self.assertEqual(["start:job:fault"],
                    [item for item in faulted.order if item.startswith("start:")],
                    "A new Job started before the first failed Attempt's report acknowledgement")
                self.assertEqual("unready:interpreter_retirement\n",
                    (root / "status").read_text(),
                    "Original report custody was not yet transferred")
                self.assertEqual(0, len(faulted.backend.generated))
                faulted.report_release.set()
                await _require_observation(
                    faulted.all_reports_settled, group, timeout=6,
                    describe=lambda: (
                        f"Faulted lane did not resume after confirmed child exit and report ACK; "
                        f"order={faulted.order!r}, generated={len(faulted.backend.generated)}, "
                        f"controllers={len(faulted.controllers)}, stop={stop.is_set()}"
                    ),
                )
                self.assertEqual(
                    [item for item in faulted.order if item.startswith(("start:", "ack:"))],
                    ["start:job:fault", "ack:job:fault", "start:job:resumed", "ack:job:resumed"],
                )
                self.assertEqual(2, len(faulted.controllers))
                self.assertEqual(1, len(faulted.backend.generated))
                self.assertEqual((), claims.live_owners())
                self.assertFalse(group.done(), "A completed Job must not stop the provider's other lanes")
                self.assertFalse(stop.is_set())
                self.assertTrue(all(controller.shutdown_ready for controller in
                                    (*faulted.controllers, *healthy.controllers)))
                reports = [request for delivery in faulted.deliveries
                           for request in delivery._transport.requests]
                self.assertEqual(["fail", "complete"],
                    [request.url.path.split("/")[-2] for request in reports])
                self.assertEqual(2, _Factory.requests["faulted"],
                    "The two original Jobs must each send one interpretation request")
            finally:
                stop.set()
                state.exited.set()
                faulted.report_release.set()
                await asyncio.wait_for(asyncio.gather(group, return_exceptions=True), 12)
                await faulted_endpoints.retire()
                await healthy_endpoints.retire()
