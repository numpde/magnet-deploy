"""Prove one analysis lane's activation, admission, recovery, and hold lifecycle."""


from __future__ import annotations

from types import SimpleNamespace


import ast


import asyncio

import json


from collections.abc import Awaitable, Callable


from dataclasses import replace


from datetime import UTC, datetime


import logging


from pathlib import Path


import tempfile


import unittest


from typing import cast


from unittest.mock import ANY, AsyncMock, call, Mock, patch


import magnet_provider.analysis_processor_readiness as _processor_readiness
import magnet_provider.controller as _controller
import magnet_provider.provider_events as _events
from provider_core.controller import ControllerFailed
from provider_core.analysis import AnalysisSuccess
from provider_core.execution import ObservationGapExpired
from provider_core.transport import ExchangeFailed
from test_live_attempt_controller import _Scenario as _LiveScenario, _response as _live_response
from provider_core.ownership import AttemptClaims


from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


from magnet_provider.analysis_contract import AnalysisOutcomeUnresolved, AnalysisFailurePolicy, AnalysisFailureRule, RunAuthority


from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    AnalysisImplementationPreparationError,
)


from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.diagnostic_text import core_failure_diagnostic


from magnet_provider.analysis_lane import ConfiguredAnalysisLane, RunningAnalysisLane


from magnet_provider.analysis_lane_service import (
    AnalysisImplementationPreparationStartupError,
    AnalysisLaneService,
    InvalidAnalysisRuntimeStartupError,
    _admit_serially,
    _construct_run_authority,
    _load_failure_policy,
    _prepare_analysis_implementation,
    _prepare_lane_activation,
    validate_analysis_lane_startup,
)


from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_IMPLEMENTATION,
)


from magnet_provider.analysis_runtime import AnalysisRuntimeOwner, PreparedRuntimeActivation


from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob
from provider_core.validation.upstream.nmr.v1.job_feed import JobPage
from provider_core.api import ApiFailure, ProviderAPI
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.transport import HttpResponse


def _live_service_unavailable_response():
    request_id = "request:recovery-outage"
    return HttpResponse(503, (
        (b"nmr-api-topology", b"dev-local"),
        (b"cache-control", b"no-store"),
        (b"content-type", b"application/problem+json"),
        (b"x-request-id", request_id.encode("ascii")),
    ), canonical_json_bytes({
        "type": "urn:nmr-api:problem:service-unavailable",
        "title": "Service unavailable",
        "status": 503,
        "instance": "urn:nmr-api:request:recovery-outage",
        "request_id": request_id,
        "code": "service_unavailable",
        "detail": "The service is temporarily unavailable.",
    }))


from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts


from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
)


from magnet_provider.provider_event_logging import ProviderEventLogging


from magnet_provider.provider_policy import AnalysisLanePolicy


from magnet_provider.provider_product import ProviderProduct


from magnet_provider.process_config_v1_7 import decode_provider_policy_v1_7


from magnet_provider.provider_status import (
    ProviderStatusBoard,
    StatusPublishError,
    _replace_status,
)


from provider_core.validation.upstream.nmr.v1.credential import ProviderCredential


from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


_FIXTURE_IDENTITY = AnalysisImplementationIdentity(
    "fixture",
    "fixture_analysis",
)


_TestPace = Callable[[asyncio.Event | None, float], Awaitable[bool]]


_TestLaneOperation = Callable[[_TestPace], Awaitable[int]]


class _LaneOperationExitedEarly(AssertionError):
    """A fixture lane returned before the test's stop authority was set."""


_ADMISSION_IDENTITY = E01_IMPLEMENTATION.identity


_LANE_SERVICE_PRODUCT = ProviderProduct(
    product_id="lane_service_fixture",
    implementations=(E01_IMPLEMENTATION,),
    decode_policy=decode_provider_policy_v1_7,
)


_FIXTURE_FAILURE_POLICY = AnalysisFailurePolicy(
    rules=(AnalysisFailureRule("fixture_failure", None),)
)


class AnalysisLaneStartupTests(unittest.TestCase):
    def test_invalid_failure_policy_has_bounded_implementation_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            policy_path = Path(temporary) / "analysis_failure_policy.toml"
            policy_path.write_text("not valid TOML =", encoding="utf-8")
            implementation = replace(
                E01_IMPLEMENTATION, failure_policy_path=policy_path
            )
            with self.assertRaises(
                AnalysisImplementationPreparationStartupError
            ) as raised:
                _prepare_lane_activation(
                    _lane_spec(implementation, _lane_policy(), Mock()),
                    _signing_credential(),
                )

        self.assertIs(raised.exception.identity, implementation.identity)
        self.assertEqual(raised.exception.stage, "analysis_implementation_preparation")
        self.assertEqual(raised.exception.preparation_stage, "failure_policy")
        self.assertEqual(raised.exception.detail, "invalid_configuration")

    def test_startup_error_rejects_unbounded_preparation_evidence(self) -> None:
        invalid = ("", "Upper", "two words", "line\nbreak", "a" * 65)
        for value in invalid:
            with self.subTest(
                field="preparation_stage", value=value
            ), self.assertRaises(ValueError):
                AnalysisImplementationPreparationStartupError(
                    _FIXTURE_IDENTITY,
                    preparation_stage=value,
                    detail="invalid_configuration",
                )
            with self.subTest(field="detail", value=value), self.assertRaises(
                ValueError
            ):
                AnalysisImplementationPreparationStartupError(
                    _FIXTURE_IDENTITY,
                    preparation_stage="failure_policy",
                    detail=value,
                )

    def test_invalid_e01_binding_document_has_implementation_evidence(self) -> None:
        failure = _v1_2_preparation_failure(
            Mock(return_value=b'private_path = "/secret/config.toml"')
        )

        self.assertIs(failure.identity, E01_IMPLEMENTATION.identity)
        self.assertEqual(failure.preparation_stage, "binding_config")
        self.assertEqual(failure.detail, "invalid_configuration")
        self.assertNotIn("secret", str(failure))

    def test_e01_binding_read_failure_has_implementation_evidence(self) -> None:
        failure = _v1_2_preparation_failure(
            Mock(
                side_effect=LocalInputSnapshotError(
                    LocalInputFailureReason.UNREADABLE
                )
            )
        )

        self.assertIs(failure.identity, E01_IMPLEMENTATION.identity)
        self.assertEqual(failure.preparation_stage, "binding_document")
        self.assertEqual(failure.detail, "unreadable")

    def test_untyped_failure_policy_parser_error_remains_fatal(self) -> None:
        failure = ValueError("private parser material")
        implementation = replace(
            _fixture_implementation(),
            parse_failure_policy=Mock(side_effect=failure),
        )

        with patch(
            "magnet_provider.analysis_lane_service.read_bounded_regular_file",
            return_value=b"fixture",
        ), self.assertRaises(ValueError) as raised:
            _load_failure_policy(implementation)

        self.assertIs(raised.exception, failure)

    def test_invalid_policy_result_stops_before_binding_preparation(self) -> None:
        preparer = Mock()
        implementation = replace(
            _fixture_implementation(),
            parse_failure_policy=Mock(return_value=object()),
            prepare=preparer,
        )

        with patch(
            "magnet_provider.analysis_lane_service.read_bounded_regular_file",
            return_value=b"fixture",
        ), self.assertRaises(
            AnalysisImplementationPreparationStartupError
        ) as raised:
            _prepare_lane_activation(
                ConfiguredAnalysisLane(implementation, _lane_policy()),
                _signing_credential(),
            )

        self.assertEqual(raised.exception.preparation_stage, "failure_policy")
        self.assertEqual(raised.exception.detail, "invalid_parser_result")
        preparer.assert_not_called()

    def test_failure_policy_read_failure_has_implementation_and_reason(self) -> None:
        implementation = _fixture_implementation()

        for reason in (
            LocalInputFailureReason.UNREADABLE,
            LocalInputFailureReason.NOT_REGULAR,
            LocalInputFailureReason.TOO_LARGE,
        ):
            with self.subTest(reason=reason), patch(
                "magnet_provider.analysis_lane_service.read_bounded_regular_file",
                side_effect=LocalInputSnapshotError(reason),
            ), self.assertRaises(
                AnalysisImplementationPreparationStartupError
            ) as raised:
                _load_failure_policy(implementation)

            self.assertIs(raised.exception.identity, implementation.identity)
            self.assertEqual(raised.exception.preparation_stage, "failure_policy")
            self.assertEqual(raised.exception.detail, reason.value)
        implementation.parse_failure_policy.assert_not_called()

    def test_lane_policy_projects_the_complete_generation_identity(self) -> None:
        scope = CreatedAtWindow(
            datetime(2026, 8, 1, tzinfo=UTC),
            datetime(2026, 9, 1, tzinfo=UTC),
        )
        policy = replace(
            _lane_policy(), generation_id="lane-generation", generation_scope=scope
        )
        credential = _signing_credential()
        authority = _construct_run_authority(
            E01_IMPLEMENTATION, policy, credential, _FIXTURE_FAILURE_POLICY
        )

        self.assertEqual(
            authority.generation.provider_ref,
            credential.provider_ref,
        )
        self.assertEqual(
            authority.generation.analysis_kind_ref,
            E01_IMPLEMENTATION.identity.analysis_kind_ref,
        )
        self.assertEqual(authority.generation.generation_id, "lane-generation")
        self.assertIs(authority.generation.scope, scope)

    def test_analysis_implementation_preparation_failure_retains_safe_owner_evidence(
        self,
    ) -> None:
        implementation = _fixture_implementation()
        configured = _lane_spec(
            implementation,
            _lane_policy(),
            Mock(
                side_effect=AnalysisImplementationPreparationError(
                    stage="endpoint_specs", reason="invalid_configuration"
                )
            ),
        )

        with self.assertRaises(
            AnalysisImplementationPreparationStartupError
        ) as raised:
            _prepare_analysis_implementation(configured)

        self.assertEqual(raised.exception.stage, "analysis_implementation_preparation")
        self.assertIs(raised.exception.identity, implementation.identity)
        self.assertEqual(raised.exception.preparation_stage, "endpoint_specs")

    def test_untyped_analysis_implementation_preparation_failure_remains_fatal(
        self,
    ) -> None:
        failure = ValueError("private unclassified binding defect")
        implementation = _fixture_implementation()
        configured = _lane_spec(
            implementation, _lane_policy(), Mock(side_effect=failure)
        )

        with self.assertRaises(ValueError) as raised:
            _prepare_analysis_implementation(configured)

        self.assertIs(raised.exception, failure)

    def test_invalid_preparer_result_stops_before_owner_construction(self) -> None:
        preparer = Mock(return_value=object())
        configured = _lane_spec(
            _fixture_implementation(),
            _lane_policy(),
            preparer,
        )

        with self.assertRaises(
            AnalysisImplementationPreparationStartupError
        ) as raised:
            _prepare_analysis_implementation(configured)

        self.assertEqual(raised.exception.preparation_stage, "runtime_activation")
        self.assertEqual(raised.exception.detail, "invalid_preparer_result")
        preparer.assert_called_once_with()


class AnalysisLaneServiceOwnershipTests(unittest.IsolatedAsyncioTestCase):

    def test_each_service_has_identity_ownership(self) -> None:
        configured = _configured_e01_lane()
        first = AnalysisLaneService(configured)
        second = AnalysisLaneService(configured)

        self.assertIs(first.configured, configured)
        self.assertIs(second.configured, configured)
        self.assertNotEqual(first, second)

    def test_invalid_owner_is_rejected_before_activation(self) -> None:
        configured = _configured_e01_lane()
        activate_owner = Mock()
        prepared = PreparedRuntimeActivation(
            construct_owner=Mock(return_value=object()),
            activate_owner=activate_owner,
        )
        service = AnalysisLaneService(configured)

        with patch(
            "magnet_provider.analysis_lane_service._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ), self.assertRaises(InvalidAnalysisRuntimeStartupError) as raised:
            service.activate(_signing_credential())

        self.assertEqual(raised.exception.detail, "invalid_runtime_owner")
        activate_owner.assert_not_called()

    async def test_invalid_activated_processor_retains_owner_for_cleanup(self) -> None:
        configured = _configured_e01_lane()
        owner = _CloseOwner()
        prepared = PreparedRuntimeActivation(
            construct_owner=Mock(return_value=owner),
            activate_owner=Mock(return_value=object()),
        )
        service = AnalysisLaneService(configured)

        with patch(
            "magnet_provider.analysis_lane_service._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ), self.assertRaises(InvalidAnalysisRuntimeStartupError) as raised:
            service.activate(_signing_credential())

        self.assertEqual(raised.exception.detail, "invalid_running_lane")
        self.assertFalse(owner.closed)
        await service.aclose()
        self.assertTrue(owner.closed)

    def test_startup_and_activation_share_invalid_preparer_rejection(self) -> None:
        prepare = Mock(return_value=object())
        configured = _lane_spec(
            _fixture_implementation(),
            _lane_policy(),
            prepare,
        )
        for operation in (
            lambda: validate_analysis_lane_startup(
                configured, _signing_credential()
            ),
            lambda: AnalysisLaneService(configured).activate(
                _signing_credential()
            ),
        ):
            with self.subTest(operation=operation), patch(
                "magnet_provider.analysis_lane_service.read_bounded_regular_file",
                return_value=b"fixture",
            ), self.assertRaises(
                AnalysisImplementationPreparationStartupError
            ) as raised:
                operation()
            self.assertEqual(raised.exception.preparation_stage, "runtime_activation")
            self.assertEqual(raised.exception.detail, "invalid_preparer_result")

    def test_activation_is_one_shot_after_preparation_failure(self) -> None:
        service = AnalysisLaneService(_configured_e01_lane())
        failure = RuntimeError("private preparation failure")
        with patch("magnet_provider.analysis_lane_service._prepare_lane_activation", side_effect=failure) as prepare:
            with self.assertRaises(RuntimeError) as first:
                service.activate(_signing_credential())
            with self.assertRaisesRegex(RuntimeError, "already been attempted"):
                service.activate(_signing_credential())
        self.assertIs(first.exception, failure)
        prepare.assert_called_once()

    def test_activation_is_one_shot_after_construction_failure(self) -> None:
        configured = _configured_e01_lane()
        failure = RuntimeError("private constructor failure")
        construct_owner = Mock(side_effect=failure)
        prepared = PreparedRuntimeActivation(
            construct_owner=construct_owner,
            activate_owner=Mock(),
        )
        service = AnalysisLaneService(configured)

        with patch(
            "magnet_provider.analysis_lane_service._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ), self.assertLogs("magnet_provider", level="ERROR") as logs:
            with self.assertRaises(RuntimeError) as first:
                service.activate(_signing_credential())
            with self.assertRaisesRegex(RuntimeError, "already been attempted"):
                service.activate(_signing_credential())

        self.assertIs(first.exception, failure)
        construct_owner.assert_called_once_with()
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "ERROR",
                    {
                        "provider_event": "analysis_implementation_activation_failed",
                        "identity.implementation_ref": "e01",
                        "identity.analysis_kind_ref": "mol_from_1h_peaks",
                        "reason": "runtime_construction_failed",
                    },
                )
            ],
        )
        self.assertNotIn("private constructor failure", logs.records[0].getMessage())


class AnalysisLaneAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_discovers_only_never_attempted_jobs(self) -> None:
        previous_job = _selection("job:previously-attempted")
        views: list[bool] = []
        intake = SimpleNamespace()

        async def jobs(
            *, analysis_kind_ref, has_provider_execution_attempt,
            limit, cursor, owner,
        ):
            self.assertIs(owner, intake)
            views.append(has_provider_execution_attempt)
            return JobPage(
                analysis_kind_ref=analysis_kind_ref,
                has_provider_execution_attempt=has_provider_execution_attempt,
                jobs=(previous_job,) if has_provider_execution_attempt else (),
                next_cursor=None,
            )

        intake.jobs = jobs
        selected = AsyncMock(
            return_value=_controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
        )
        with patch(
            "magnet_provider.controller.run_selected_job", selected
        ), patch("magnet_provider.provider_status._replace_status"):
            result = await _admit_serially(
                **_admission_arguments(
                    intake, asyncio.Event(), Path("/unused"),
                    AsyncMock(return_value=True),
                )
            )

        self.assertEqual(result, 0)
        self.assertEqual(views, [False])
        selected.assert_not_awaited()


    async def test_selected_job_feed_recovery_keeps_later_jobs_from_the_same_page(self):
        first, second = _selection("job:first"), _selection("job:second")
        provider = _FeedClient((JobPage(
            analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
            has_provider_execution_attempt=False,
            jobs=(first, second), next_cursor=None,
        ),))
        selected = AsyncMock(side_effect=(
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING,
            _controller.SelectedJobDisposition.EXIT_SUCCESS,
        ))
        with patch("magnet_provider.controller.run_selected_job", selected), patch(
            "magnet_provider.provider_status._replace_status",
        ):
            result = await _admit_serially(**_admission_arguments(
                provider, asyncio.Event(), Path("/unused"), AsyncMock(),
            ))
        self.assertEqual(result, 0)
        self.assertEqual([call.args[0] for call in selected.await_args_list], [first, second])
        self.assertEqual(provider.reads, 1)


    async def test_recovery_status_failure_preserves_analysis_outcome(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            failure = StatusPublishError()
            _prepare_with_availability_recovery(scenario, self)
            with patch("magnet_provider.provider_status._replace_status", side_effect=lambda _path, status: _fail_ready(status, failure)):
                with self.assertRaises(StatusPublishError) as caught:
                    await scenario.run()
            self.assertIs(caught.exception, failure)
            self.assertTrue(scenario.processor.executed)
            self.assertEqual(len(scenario.deliveries[0]._transport.requests), 1)
            self.assertTrue(scenario.controllers[0].shutdown_ready)

    async def test_interpreter_event_sink_failure_is_reported_without_blocking_next_job(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            failure = OSError('private event sink failure')
            failure.__cause__ = ApiFailure(
                'read model', 'private cause',
                response=HttpResponse(503, ((b'x-request-id', b'private-key-marker'),), b''),
            )
            create_session = scenario.processor.create_session

            def create_with_diagnostic(**settings):
                session = create_session(**settings)
                session.interpreter_diagnostic_failure = failure
                return session

            scenario.processor.create_session = create_with_diagnostic
            with patch("magnet_provider.provider_status._replace_status"), self.assertLogs("magnet_provider", level="WARNING") as logs:
                await scenario.run()
                await scenario.run(job="job:two")
            self.assertIn("unexpected_internal_exception", "\n".join(logs.output))
            self.assertNotIn('private event sink failure', "\n".join(logs.output))
            self.assertNotIn('private-key-marker', "\n".join(logs.output))
            self.assertTrue(scenario.processor.executed)
            self.assertEqual(len(scenario.deliveries), 2)
            self.assertTrue(all(len(delivery._transport.requests) == 1 for delivery in scenario.deliveries))
            self.assertTrue(scenario.controllers[0].shutdown_ready)

    async def test_failed_fallback_diagnostic_does_not_block_next_job(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            create_session = scenario.processor.create_session
            original_emit = ProviderEventLogging.emit

            def create_with_diagnostic(**settings):
                session = create_session(**settings)
                session.interpreter_diagnostic_failure = OSError('private first sink failure')
                return session

            def emit_except_fallback(owner, event):
                if isinstance(event, _events.UnexpectedInternalException):
                    raise OSError('private second sink failure')
                return original_emit(owner, event)

            scenario.processor.create_session = create_with_diagnostic
            with patch("magnet_provider.provider_status._replace_status"), patch.object(ProviderEventLogging, 'emit', emit_except_fallback):
                await scenario.run()
                await scenario.run(job="job:two")
            self.assertEqual(len(scenario.deliveries), 2)
            self.assertTrue(all(len(delivery._transport.requests) == 1 for delivery in scenario.deliveries))

    async def test_historical_interruption_is_reported_without_blocking_next_job(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            create_session = scenario.processor.create_session

            def create_with_interruption(**settings):
                session = create_session(**settings)
                session.interpreter_interruption_failure = OSError(5, 'private historical failure')
                return session

            scenario.processor.create_session = create_with_interruption
            with patch("magnet_provider.provider_status._replace_status"), self.assertLogs("magnet_provider", level="WARNING") as logs:
                await scenario.run()
                await scenario.run(job="job:two")
            self.assertIn('OSError', '\n'.join(logs.output))
            self.assertNotIn('private historical failure', '\n'.join(logs.output))
            self.assertEqual(len(scenario.deliveries), 2)

    async def test_interpreter_event_sink_failure_preserves_unresolved_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            fault = AnalysisOutcomeUnresolved('outcome unknown')
            sink_failure = OSError('private event sink failure')
            _prepare_with_availability_recovery(scenario, self, fault=fault)
            create_session = scenario.processor.create_session

            def create_with_diagnostic(**settings):
                session = create_session(**settings)
                session.interpreter_diagnostic_failure = sink_failure
                return session

            scenario.processor.create_session = create_with_diagnostic
            with patch("magnet_provider.provider_status._replace_status"), self.assertLogs("magnet_provider", level="WARNING") as logs:
                await scenario.run()
            self.assertIn("analysis_attempt_held", "\n".join(logs.output))
            self.assertIn("unexpected_internal_exception", "\n".join(logs.output))
            self.assertIn(scenario.controllers[0], scenario.claims.live_owners())
            self.assertFalse(scenario.processor.executed)
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])

    async def test_recovered_observation_identifies_the_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            lane = scenario.lane
            policy = replace(
                lane.configured.policy,
                operational_poll_interval_seconds=0.05,
                maximum_cancellation_observation_gap_seconds=0.5,
            )
            scenario.lane = replace(lane, configured=replace(lane.configured, policy=policy))
            original_api = scenario.api
            observed_reads = []

            def api_with_observation_outage(*, intake=False):
                client = original_api(intake=intake)
                read_attempt = client.read_attempt

                async def record_read_attempt(execution_attempt_ref, *args, **kwargs):
                    observed_reads.append(execution_attempt_ref)
                    return await read_attempt(execution_attempt_ref, *args, **kwargs)

                client.read_attempt = record_read_attempt
                exchange = client._transport.exchange
                failed = False

                async def respond(request, **settings):
                    nonlocal failed
                    if request.method == "GET" and "/execution-attempts/" in request.url.path and not failed:
                        failed = True
                        await asyncio.sleep(0.25)
                        return _live_service_unavailable_response()
                    if request.method == "GET" and "/execution-attempts/" in request.url.path:
                        await asyncio.sleep(0.1)
                    return await exchange(request, **settings)

                client._transport.exchange = respond
                return client

            scenario.api = api_with_observation_outage
            with patch("magnet_provider.provider_status._replace_status"), patch(
                "provider_core.execution.random.uniform", return_value=0.001,
            ):
                await scenario.run()
            self.assertGreaterEqual(len(observed_reads), 2)
            self.assertEqual(len(set(observed_reads)), 1)
            self.assertTrue(scenario.processor.executed)
            requests = scenario.apis[0]._transport.requests
            self.assertEqual(sum(request.url.path.endswith("/start") for request in requests), 1)
            self.assertEqual(len(scenario.processor.sessions), 1)
            scenario.processor.sessions[0].execute.assert_awaited_once()

    async def test_recovered_condition_reuses_attempt_and_executes_once(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            lane = scenario.lane
            policy = replace(
                lane.configured.policy,
                operational_poll_interval_seconds=0.05,
                maximum_cancellation_observation_gap_seconds=0.5,
            )
            scenario.lane = replace(lane, configured=replace(lane.configured, policy=policy))

            create_session = scenario.processor.create_session

            def create_session_with_condition(**settings):
                session = create_session(**settings)
                execute = session.execute

                async def report_then_execute(prepared, *, report_condition):
                    await report_condition("analysis_started")
                    return await execute(prepared, report_condition=report_condition)

                session.execute = AsyncMock(side_effect=report_then_execute)
                return session

            scenario.processor.create_session = create_session_with_condition
            original_api = scenario.api
            condition_requests = []

            def api_with_condition_outage(*, intake=False):
                client = original_api(intake=intake)
                if not intake:
                    exchange = client._transport.exchange
                    failed = False

                    async def respond(request, **settings):
                        nonlocal failed
                        if (
                            request.method == "PUT"
                            and request.url.path.endswith("/progress")
                            and json.loads(request.content).get("condition_code") == "analysis_started"
                        ):
                            condition_requests.append(request)
                            if not failed:
                                failed = True
                                return _live_service_unavailable_response()
                        if request.method == "PUT" and request.url.path.endswith("/progress"):
                            await asyncio.sleep(0.1)
                        return await exchange(request, **settings)

                    client._transport.exchange = respond
                return client

            scenario.api = api_with_condition_outage
            with patch("magnet_provider.provider_status._replace_status"), patch(
                "provider_core.execution.random.uniform", return_value=0.01,
            ):
                await scenario.run()

            requests = scenario.apis[0]._transport.requests
            starts = [request for request in requests if request.url.path.endswith("/start")]
            self.assertEqual(len(starts), 1)
            self.assertEqual(len(condition_requests), 2)
            self.assertEqual(condition_requests[0].url.path, condition_requests[1].url.path)
            self.assertEqual(condition_requests[0].content, condition_requests[1].content)
            self.assertEqual(len(scenario.processor.sessions), 1)
            scenario.processor.sessions[0].execute.assert_awaited_once()
            self.assertTrue(scenario.processor.executed)
            self.assertEqual(len(scenario.deliveries[0]._transport.requests), 1)
            self.assertTrue(scenario.controllers[0].shutdown_ready)


    async def test_retained_control_error_outranks_plain_process_fault(self):
        for fault in (AnalysisOutcomeUnresolved("no verified outcome"), RuntimeError("private scientific fault")):
            with self.subTest(fault=type(fault).__name__), tempfile.TemporaryDirectory() as directory:
                scenario = _LiveScenario(directory)
                _ready_live_scenario(scenario)
                failure = StatusPublishError()
                _prepare_with_availability_recovery(scenario, self, fault=fault)
                with patch("magnet_provider.provider_status._replace_status", side_effect=lambda _path, status: _fail_ready(status, failure)):
                    with self.assertRaises(ExceptionGroup) as caught:
                        await scenario.run()
                self.assertIs(caught.exception.exceptions[0], failure)
                self.assertIsInstance(caught.exception.exceptions[1], ControllerFailed)
                self.assertIs(caught.exception.exceptions[1].cause.cause, fault)
                self.assertFalse(scenario.processor.executed)
                self.assertEqual(scenario.deliveries[0]._transport.requests, [])

    async def test_unresolved_attempt_reports_safe_original_cause(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            fault = AnalysisOutcomeUnresolved("no verified outcome")
            fault.__cause__ = OSError(104, "private transport detail")
            _prepare_with_availability_recovery(scenario, self, fault=fault)
            with patch("magnet_provider.provider_status._replace_status"), self.assertLogs("magnet_provider", level="WARNING") as logs:
                await scenario.run()
            rendered = "\n".join(logs.output)
            self.assertIn('"errno": 104', rendered)
            self.assertIn("this Attempt remains held without repeating the calculation", rendered)
            self.assertNotIn("private transport detail", rendered)
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])
            self.assertTrue(scenario.controllers[0].shutdown_ready)
            self.assertIn(scenario.controllers[0], scenario.claims.live_owners())

    async def test_unresolved_attempt_retains_independent_retirement_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            fault = AnalysisOutcomeUnresolved("no verified outcome")
            cleanup = OSError(13, "private cleanup detail")
            _prepare_with_availability_recovery(scenario, self, fault=fault)
            create_session = scenario.processor.create_session

            def create_with_failed_retirement(**settings):
                session = create_session(**settings)
                original_retire = session.retire
                attempts = 0

                async def retire():
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise cleanup
                    await original_retire()

                session.retire = retire
                return session

            scenario.processor.create_session = create_with_failed_retirement
            with patch("magnet_provider.provider_status._replace_status"):
                with self.assertRaises(ControllerFailed) as caught:
                    await scenario.run()
            diagnostic = core_failure_diagnostic(caught.exception)
            self.assertIn('"errno": 13', diagnostic)
            self.assertNotIn("private cleanup detail", diagnostic)
            self.assertIs(caught.exception.cause.cause, fault)
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])

    async def test_unresolved_with_independent_api_failure_preserves_both_without_continuing(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            unresolved = AnalysisOutcomeUnresolved("no verified outcome")
            unresolved.__cause__ = OSError(104, "private-transport-marker")
            _prepare_with_availability_recovery(
                scenario, self, fault=unresolved,
            )
            original_run = _controller.AttemptController.run
            api_failure = ApiFailure(
                "read Attempt", "unavailable",
                response=HttpResponse(503, (), b"private-response-marker"),
            )

            async def run_with_retained_api_failure(controller, pending):
                try:
                    return await original_run(controller, pending)
                except ControllerFailed as failure:
                    failure.cause.api_failure = api_failure
                    raise

            with patch("magnet_provider.provider_status._replace_status"), patch.object(
                _controller.AttemptController, "run", new=run_with_retained_api_failure,
            ), self.assertRaises(ControllerFailed) as caught:
                await scenario.run()
            self.assertIs(caught.exception.cause.cause, unresolved)
            self.assertIs(caught.exception.cause.api_failure, api_failure)
            rendered = core_failure_diagnostic(caught.exception)
            self.assertIn('"status": 503', rendered)
            self.assertIn('"errno": 104', rendered)
            self.assertNotIn("private-response-marker", rendered)
            self.assertNotIn("private-transport-marker", rendered)

    async def test_unresolved_job_excludes_itself_but_allows_another_job(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            create_session = scenario.processor.create_session

            def create_unresolved_session(**settings):
                session = create_session(**settings)
                session.execute = AsyncMock(side_effect=AnalysisOutcomeUnresolved("no verified outcome"))
                return session

            scenario.processor.create_session = create_unresolved_session
            with patch("magnet_provider.provider_status._replace_status"):
                await scenario.run("job:a")
                held, = scenario.controllers
                scenario.processor.create_session = create_session
                await scenario.run("job:b")
                await scenario.run("job:a")
            self.assertTrue(held.shutdown_ready)
            self.assertEqual(scenario.claims.live_owners(), (held,))
            self.assertEqual(len(scenario.controllers), 2)
            scenario.processor.sessions[0].execute.assert_awaited_once()
            self.assertIsNot(scenario.apis[0], scenario.apis[1])
            self.assertIsNot(scenario.deliveries[0], scenario.deliveries[1])
            self.assertEqual(len(scenario.deliveries[0]._transport.requests), 0)
            self.assertEqual(len(scenario.deliveries[1]._transport.requests), 1)
            self.assertEqual(scenario.order.count("input:job:a"), 1)

    async def test_observation_gap_holds_attempt_without_starting_science(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            lane = scenario.lane
            policy = replace(lane.configured.policy, maximum_cancellation_observation_gap_seconds=0.05)
            scenario.lane = replace(lane, configured=replace(lane.configured, policy=policy))
            transport_type = type(scenario.intake._transport)
            original_exchange = transport_type.exchange
            reads = []

            async def outage(transport, request, **options):
                if not transport.intake and request.method == "GET":
                    reads.append(request)
                    return _live_response({"private": "response-canary"}, status=503)
                return await original_exchange(transport, request, **options)

            with patch("magnet_provider.provider_status._replace_status"), patch.object(
                transport_type, "exchange", new=outage,
            ), self.assertLogs("magnet_provider", level="WARNING") as logs:
                await scenario.run()
            self.assertTrue(reads)
            self.assertFalse(scenario.processor.executed)
            scenario.processor.sessions[0].prepare.assert_not_awaited()
            scenario.processor.sessions[0].execute.assert_not_awaited()
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])
            held, = scenario.controllers
            self.assertTrue(held.shutdown_ready)
            self.assertEqual(scenario.claims.live_owners(), (held,))
            execution_failure = held.last_failure.cause
            self.assertIs(execution_failure.api_failure, execution_failure.cause.cause)
            rendered = "\n".join(logs.output)
            self.assertIn("observation_gap_expired", rendered)
            self.assertNotIn("response-canary", rendered)


    async def test_gap_after_returned_science_retains_unhanded_result(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            lane = scenario.lane
            policy = replace(lane.configured.policy, maximum_cancellation_observation_gap_seconds=0.5)
            scenario.lane = replace(lane, configured=replace(lane.configured, policy=policy))
            transport_type = type(scenario.intake._transport)
            original_exchange = transport_type.exchange

            async def outage(transport, request, **options):
                if not transport.intake and request.method == "GET" and scenario.processor.executed:
                    return _live_response({"private": "response-canary"}, status=503)
                return await original_exchange(transport, request, **options)

            with patch("magnet_provider.provider_status._replace_status"), patch.object(
                transport_type, "exchange", new=outage,
            ), self.assertRaises(ControllerFailed) as caught:
                await scenario.run()
            self.assertTrue(scenario.processor.executed)
            execution_failure = caught.exception.cause
            self.assertIs(type(execution_failure.cause), ObservationGapExpired)
            self.assertTrue(execution_failure.cause.read_started)
            self.assertEqual(execution_failure.cause.cause.status, 503)
            self.assertIs(type(execution_failure.outcome), AnalysisSuccess)
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])
            held, = scenario.controllers
            self.assertFalse(held.shutdown_ready)
            self.assertEqual(scenario.claims.live_owners(), (held,))

    async def test_cuda_retry_readiness_refusal_is_explained_in_lane_event(self):
        from magnet_provider.runner_session import ScientificRetryRequiresCpu

        failure = ScientificRetryRequiresCpu()
        failure.__cause__ = OSError("private-readiness-cause")
        processor = _ReadyProcessor()
        processor.ensure_ready = AsyncMock(side_effect=failure)
        provider = _FeedClient(())
        with patch("magnet_provider.provider_status._replace_status"), self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs:
            result = await _admit_serially(**_admission_arguments(
                provider, asyncio.Event(), Path("/unused"), AsyncMock(return_value=False),
                analysis_processor=processor,
            ))
        self.assertEqual(result, 1)
        rendered = "\n".join(logs.output)
        self.assertIn("scientific retry requires a CPU runner", rendered)
        self.assertNotIn("private-readiness-cause", rendered)

    async def test_gap_retirement_race_retains_nested_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            lane = scenario.lane
            policy = replace(lane.configured.policy, maximum_cancellation_observation_gap_seconds=0.1)
            scenario.lane = replace(lane, configured=replace(lane.configured, policy=policy))
            transport_type = type(scenario.intake._transport)
            original_exchange = transport_type.exchange
            original_retire = transport_type.retire
            nested = OSError(13, "PRIVATE_CLEANUP")
            gate = asyncio.Event()

            async def outage(transport, request, *, maximum_bytes, owner):
                if not transport.intake and request.method == "GET":
                    transport.pending_owner = owner
                    transport.retirement_confirmed = False
                    raise ExchangeFailed("scripted exchange", primary=TimeoutError(), cleanup_failures=(nested,))
                return await original_exchange(transport, request, maximum_bytes=maximum_bytes, owner=owner)

            async def retire(transport, *, owner):
                if not transport.intake and transport.pending_owner is not None:
                    gate.set()
                    try:
                        await asyncio.sleep(2)
                    finally:
                        transport.pending_owner = None
                        transport.retirement_confirmed = True
                    return
                await original_retire(transport, owner=owner)

            with patch("magnet_provider.provider_status._replace_status"), patch.object(
                transport_type, "exchange", new=outage,
            ), patch.object(transport_type, "retire", new=retire), self.assertRaises(ControllerFailed) as caught:
                await scenario.run()
            self.assertTrue(gate.is_set())
            held, = scenario.controllers
            self.assertTrue(held.shutdown_ready)
            self.assertIs(caught.exception, held.last_failure)
            error = held.last_failure.cause
            self.assertIs(type(error.cause), ObservationGapExpired)
            self.assertIs(error.api_failure, error.cause.cause)
            self.assertEqual(error.cleanup_failures, ())
            self.assertIn(nested, error.api_failure.cause.cleanup_failures)
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])

    async def test_ready_requires_processor_and_protocol_valid_feed(self) -> None:
        stop = asyncio.Event()
        processor = _ReadyProcessor((False, True))
        statuses: list[str] = []

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            return False

        def publish(_path: Path, value: str) -> None:
            statuses.append(value)
            if value == "ready":
                stop.set()

        with patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=publish,
        ):
            exit_code = await _admit_serially(
                **_admission_arguments(
                    _FeedClient(
                        (
                            JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                                has_provider_execution_attempt=False,
                                jobs=(),
                                next_cursor=None,
                            ),
                        )
                    ),
                    stop,
                    Path("/unused"),
                    pace,
                    analysis_processor=processor,
                )
            )
        self.assertEqual(exit_code, 0)
        self.assertEqual(processor.readiness_checks, 2)
        self.assertEqual(
            statuses,
            ["unready:processor", "unready:server_a", "ready"],
        )

    async def test_admission_forwards_the_exact_running_lane(self) -> None:
        page = JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
            has_provider_execution_attempt=False,
            jobs=(_selection("job:first"),),
            next_cursor=None,
        )
        arguments = _admission_arguments(
            _FeedClient((page,)), asyncio.Event(), Path("/unused"), AsyncMock()
        )
        lane = arguments["lane"]
        selected = AsyncMock(
            return_value=_controller.SelectedJobDisposition.EXIT_SUCCESS
        )

        with patch(
            "magnet_provider.controller.run_selected_job", selected
        ), patch("magnet_provider.provider_status._replace_status"):
            result = await _admit_serially(**arguments)

        self.assertEqual(result, 0)
        self.assertIs(selected.call_args.kwargs["lane"], lane)

    async def test_retains_one_traversal_across_terminal_candidates(self) -> None:
        first, second = _selection("job:first"), _selection("job:second")
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(first, second),
                    next_cursor=None,
                ),
            )
        )
        stop = asyncio.Event()
        pace_calls: list[float] = []

        async def pace(_stop: asyncio.Event | None, interval: float) -> bool:
            pace_calls.append(interval)
            stop.set()
            return True

        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "status"
            scripted_run = AsyncMock(
                side_effect=(
                    _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
                    _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
                )
            )
            with patch(
                "magnet_provider.controller.run_selected_job",
                scripted_run,
            ):
                exit_code = await _admit_serially(
                    **_admission_arguments(provider, stop, status, pace)
                )
        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.views, [False])
        self.assertEqual(scripted_run.await_count, 2)
        self.assertEqual(pace_calls, [5.0])


    async def test_processor_unavailability_waits_for_recovery_before_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            scenario.processor.ensure_ready = AsyncMock(side_effect=(False, True, True, True))
            statuses = []
            with patch("magnet_provider.provider_status._replace_status", side_effect=lambda _path, status: statuses.append(status)):
                result = await scenario.run()
            self.assertIs(result, _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
            self.assertEqual(len(scenario.verified), 2)
            self.assertEqual(len(scenario.controllers), 1)
            self.assertTrue(scenario.processor.executed)
            self.assertIn("unready:processor", statuses)
            self.assertEqual(statuses[-1], "ready")


    async def test_stop_during_processor_recovery_does_not_republish_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)

            async def stop_readiness():
                scenario.status.stop_event.set()
                return True

            scenario.processor.ensure_ready = AsyncMock(side_effect=stop_readiness)
            statuses = []
            with patch("magnet_provider.provider_status._replace_status", side_effect=lambda _path, status: statuses.append(status)):
                result = await scenario.run()
            self.assertIs(result, _controller.SelectedJobDisposition.EXIT_SUCCESS)
            self.assertEqual(scenario.controllers, [])
            self.assertFalse(scenario.processor.executed)
            self.assertNotIn("ready", statuses)


    async def test_selected_job_outage_remains_until_fresh_feed_response(self):
        first, second = _selection("job:first"), _selection("job:second")
        provider = _FeedClient((
            JobPage(_ADMISSION_IDENTITY.analysis_kind_ref, False, (first, second), None),
            JobPage(_ADMISSION_IDENTITY.analysis_kind_ref, False, (), None),
        ))
        stop = asyncio.Event()
        statuses = []
        selected_jobs = []

        async def selected(selection, **arguments):
            selected_jobs.append(selection)
            board = arguments["status_board"]
            lane = arguments["lane"]
            if selection is first:
                board.set_feed_available(lane.identity.implementation_ref, False)
                return _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING
            self.assertIs(selection, second)
            self.assertEqual(statuses[-1], "unready:server_a")
            self.assertEqual(provider.reads, 1)
            return _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL

        async def pace(interrupt, interval):
            self.assertIs(interrupt, stop)
            self.assertEqual(interval, 5)
            self.assertEqual(provider.reads, 2)
            self.assertEqual(statuses[-1], "ready")
            stop.set()
            return True

        with patch("magnet_provider.controller.run_selected_job", side_effect=selected), patch(
            "magnet_provider.provider_status._replace_status", side_effect=lambda _path, value: statuses.append(value),
        ):
            result = await _admit_serially(**_admission_arguments(provider, stop, Path("/unused"), pace))
        self.assertEqual(result, 0)
        self.assertEqual(selected_jobs, [first, second])
        self.assertEqual(provider.views, [False, False])
        self.assertEqual(statuses, ["unready:server_a", "ready", "unready:server_a", "ready"])


    async def test_feed_recovery_is_observed_before_ready_is_restored(self) -> None:
        provider = _FeedClient(
            (
                _feed_failure(),
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(),
                    next_cursor=None,
                ),
            )
        )
        stop = asyncio.Event()
        pace_count = 0

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            nonlocal pace_count
            pace_count += 1
            if pace_count == 1:
                self.assertEqual(statuses, ["unready:server_a"])
                self.assertEqual(
                    [_logged_event(record) for record in logs.records],
                    [("INFO", {"provider_event": "provider_intake_read_failed", "operation": "jobs", "implementation_ref": _ADMISSION_IDENTITY.implementation_ref, "detail": ANY}),
             ("INFO", {"provider_event": "job_feed_unavailable", "implementation_ref": _ADMISSION_IDENTITY.implementation_ref,
                        "reason": "api_read_failure", "retry_interval_seconds": "5.0"})],
                )
            if pace_count == 2:
                stop.set()
                return True
            return False

        statuses: list[str] = []
        with patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=lambda _path, value: statuses.append(value),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            exit_code = await _admit_serially(
                **_admission_arguments(
                    provider,
                    stop,
                    Path("/unused"),
                    pace,
                )
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.views, [False, False])
        self.assertEqual(statuses, ["unready:server_a", "ready"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "provider_intake_read_failed", "operation": "jobs", "implementation_ref": _ADMISSION_IDENTITY.implementation_ref, "detail": ANY}),
             ("INFO", {"provider_event": "job_feed_unavailable", "implementation_ref": _ADMISSION_IDENTITY.implementation_ref,
                "reason": "api_read_failure", "retry_interval_seconds": "5.0"}),
             ("INFO", {"provider_event": "job_feed_recovered", "implementation_ref": _ADMISSION_IDENTITY.implementation_ref})],
        )

    async def test_page_budget_holds_capacity_without_restarting(self) -> None:
        selection = _selection("job:first")
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(selection,),
                    next_cursor="page_two",
                ),
            )
        )
        stop = asyncio.Event()
        statuses: list[str] = []

        def publish(_path: Path, value: str) -> None:
            statuses.append(value)
            if value == "unready:feed_capacity":
                stop.set()

        arguments = _admission_arguments(
            provider,
            stop,
            Path("/unused"),
            AsyncMock(),
            policy=replace(_lane_policy(), feed_maximum_pages=1),
        )
        with (
            self.assertLogs(
                "magnet_provider",
                level="INFO",
            ) as logs,
            patch(
                "magnet_provider.controller.run_selected_job",
                AsyncMock(
                    return_value=_controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
                ),
            ) as selected_job,
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ),
        ):
            exit_code = await _admit_serially(**arguments)

        self.assertEqual(exit_code, 1)
        self.assertEqual(provider.reads, 1)
        selected_job.assert_awaited_once()
        self.assertEqual(
            statuses,
            ["unready:server_a", "ready", "unready:feed_capacity"],
        )
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "feed_capacity_reached",
                        "has_provider_execution_attempt": False,
                    },
                )
            ],
        )


    async def test_hold_evidence_survives_status_publication_failure(self) -> None:
        selection = _selection("job:first")
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(selection,),
                    next_cursor="page_two",
                ),
            )
        )
        arguments = _admission_arguments(
            provider,
            asyncio.Event(),
            Path("/unused"),
            AsyncMock(),
            policy=replace(_lane_policy(), feed_maximum_pages=1),
        )

        def publish(_path: Path, value: str) -> None:
            if value == "unready:feed_capacity":
                raise StatusPublishError()

        with (
            self.assertLogs(
                "magnet_provider",
                level="INFO",
            ) as logs,
            patch(
                "magnet_provider.controller.run_selected_job",
                AsyncMock(
                    return_value=_controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL
                ),
            ),
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ),
        ):
            exit_code = await _admit_serially(**arguments)

        self.assertEqual(exit_code, 1)
        self.assertIn("StatusPublishError", _logged_event(logs.records[-1])[1]["detail"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "feed_capacity_reached",
                        "has_provider_execution_attempt": False,
                    },
                ),
                ("INFO", {"provider_event": "status_publish_failed", "detail": ANY}),
            ],
        )


    async def test_selected_job_outage_is_reported_before_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            failure = ApiFailure("read Job input", "unavailable", response=HttpResponse(503, (), b""))
            scenario.intake.job_input = AsyncMock(side_effect=failure)
            scenario.intake.can_retry_read = Mock(return_value=True)
            effects = []

            async def pace(stop, interval, **options):
                self.assertIs(stop, scenario.status.stop_event)
                self.assertEqual(effects[-1], "unready:server_a")
                effects.append("retry")
                return False

            scenario.pace = pace
            with patch("magnet_provider.provider_status._replace_status", side_effect=lambda _path, status: effects.append(status)), self.assertLogs("magnet_provider", logging.INFO) as logs:
                result = await scenario.run()
            self.assertIs(result, _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING)
            self.assertEqual(effects, ["unready:server_a", "retry"])
            self.assertTrue(any("provider_intake_read_failed" in record.getMessage() for record in logs.records))
            self.assertEqual(scenario.controllers, [])


    async def test_expired_attempt_reports_and_revalidates_before_continuing(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            original_api = scenario.api

            def expiry_api():
                api = original_api()
                exchange = api._transport.exchange

                async def expired_after_result(request, **settings):
                    if request.method == "GET" and "/execution-attempts/" in request.url.path and scenario.processor.executed:
                        return _live_response({
                            "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                            "execution_attempt_ref": api._transport.attempt,
                            "job_ref": api._transport.job,
                            "state": "expired", "job_state": "open",
                        })
                    return await exchange(request, **settings)

                api._transport.exchange = expired_after_result
                return api

            scenario.api = expiry_api
            readiness = AsyncMock(wraps=scenario.processor.ensure_ready)
            scenario.processor.ensure_ready = readiness
            with self.assertLogs("magnet_provider", logging.INFO) as logs:
                result = await scenario.run()
            self.assertIs(result, _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL)
            self.assertTrue(scenario.processor.executed)
            self.assertEqual(scenario.deliveries[0]._transport.requests, [])
            self.assertTrue(any("attempt_expired" in record.getMessage() for record in logs.records))
            self.assertEqual(readiness.await_count, 2)
            self.assertTrue(scenario.controllers[0].shutdown_ready)

    async def test_graceful_stop_does_not_abort_terminal_redelivery(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            scenario.retry_delivery = True

            async def stop_after_handoff():
                await scenario.delivery_entered.wait()
                scenario.status.stop_event.set()

            stopper = asyncio.create_task(stop_after_handoff())
            try:
                await asyncio.wait_for(scenario.run(), 4)
            finally:
                await stopper
            self.assertEqual(len(scenario.deliveries[0]._transport.requests), 2)
            self.assertTrue(scenario.controllers[0].shutdown_ready)


    async def test_redelivery_status_failure_does_not_report_a_false_hold(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            scenario.refuse_delivery = True
            failure = StatusPublishError()

            def fail_redelivery(_path, status):
                if status == "unready:terminal_redelivery":
                    raise failure

            with patch("magnet_provider.provider_status._replace_status", side_effect=fail_redelivery):
                with self.assertRaises(ControllerFailed) as caught:
                    await asyncio.wait_for(scenario.run(), 3)
            self.assertIs(caught.exception.cause.cause, failure)
            self.assertFalse(scenario.controllers[0].shutdown_ready)
            self.assertIn(scenario.controllers[0], scenario.claims.live_owners())


    async def test_feed_protocol_failure_is_fatal_before_ready(self) -> None:
        failure = _feed_failure()
        provider = _FeedClient((failure,), retryable=False)
        pace = AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "status"
            with (
                self.assertLogs(
                    "magnet_provider",
                    level="INFO",
                ) as logs,
                patch(
                    "magnet_provider.provider_status._replace_status",
                    wraps=_replace_status,
                ) as publish,
            ):
                exit_code = await _admit_serially(
                    **_admission_arguments(
                        provider,
                        asyncio.Event(),
                        status,
                        pace,
                    )
                )
            self.assertEqual(status.read_bytes(), b"unready:fatal\n")
        self.assertEqual(exit_code, 1)
        self.assertEqual(
            [published.args[1] for published in publish.call_args_list],
            ["unready:server_a", "unready:fatal"],
        )
        pace.assert_not_awaited()
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                ("INFO", {"provider_event": "provider_intake_read_failed", "operation": "jobs",
                          "implementation_ref": _ADMISSION_IDENTITY.implementation_ref, "detail": ANY}),
                (
                    "INFO",
                    {
                        "provider_event": "fatal_run",
                        "implementation_ref": _ADMISSION_IDENTITY.implementation_ref,
                        "error.reason": (
                            "provider_feed_read_failed"
                        ),
                    },
                )
            ],
        )

    async def test_feed_retirement_failure_keeps_original_api_failure_in_operator_evidence(self):
        failure = _feed_failure()
        provider = _FeedClient((failure,), retryable=False)
        provider.retire = AsyncMock(side_effect=PermissionError(13, "private retirement marker"))
        with self.assertLogs("magnet_provider", level="INFO") as logs, patch(
            "magnet_provider.provider_status._replace_status",
        ):
            result = await _admit_serially(**_admission_arguments(
                provider, asyncio.Event(), Path("/unused"), AsyncMock(),
            ))
        self.assertEqual(result, 1)
        rendered = "\n".join(record.getMessage() for record in logs.records)
        self.assertIn("unexpected_internal_exception", rendered)
        self.assertIn("ApiFailure", rendered)
        self.assertIn('"status": 503', rendered)
        self.assertIn('"errno": 13', rendered)
        self.assertNotIn("private retirement marker", rendered)
        event = next(_logged_event(record)[1] for record in logs.records
                     if _logged_event(record)[1]["provider_event"] == "unexpected_internal_exception")
        graph = json.loads(event["detail"])
        self.assertEqual(graph["exception_type"], "PermissionError")
        self.assertEqual(graph["errno"], 13)
        context = next(edge["failure"] for edge in graph["relationships"] if edge["relationship"] == "context")
        self.assertEqual(context["exception_type"], "ApiFailure")
        self.assertEqual(context["status"], 503)

    async def test_status_failure_does_not_attempt_a_repair_write(self) -> None:
        with patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=StatusPublishError(),
        ) as publisher, self.assertLogs("magnet_provider", logging.INFO) as logs:
            exit_code = await _admit_serially(
                **_admission_arguments(
                    _FeedClient(()),
                    asyncio.Event(),
                    Path("/unused"),
                    AsyncMock(),
                )
            )
        self.assertEqual(exit_code, 1)
        self.assertIn("StatusPublishError", _logged_event(logs.records[-1])[1]["detail"])
        self.assertEqual(publisher.call_count, 1)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "status_publish_failed", "detail": ANY})],
        )

    async def test_feed_outage_precedes_its_failed_status_projection(self) -> None:
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(),
                    next_cursor=None,
                ),
                _feed_failure(),
            )
        )
        effects: list[object] = []
        event_logging = Mock(spec=ProviderEventLogging)
        event_logging.emit.side_effect = effects.append

        def publish(_path: Path, status: str) -> None:
            effects.append(("status", status))
            if status == "unready:server_a" and ("status", "ready") in effects:
                raise StatusPublishError()

        pace = AsyncMock(return_value=False)
        with patch.object(
            ProviderEventLogging,
            "load",
            return_value=event_logging,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=publish,
        ):
            result = await _admit_serially(
                **_admission_arguments(
                    provider,
                    asyncio.Event(),
                    Path("/unused"),
                    pace,
                )
            )

        outage = _events.JobFeedUnavailable(implementation_ref=_ADMISSION_IDENTITY.implementation_ref,
            reason="api_read_failure", retry_interval_seconds="5.0")
        failed_status = ("status", "unready:server_a")
        self.assertEqual(result, 1)
        failed_status_index = max(
            index
            for index, effect in enumerate(effects)
            if effect == failed_status
        )
        self.assertLess(effects.index(outage), failed_status_index)
        self.assertTrue(any(type(effect) is _events.StatusPublishFailed for effect in effects))
        pace.assert_awaited_once_with(ANY, 5.0)

    async def test_selected_job_outage_precedes_failed_status_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            scenario = _LiveScenario(directory)
            _ready_live_scenario(scenario)
            scenario.intake.job_input = AsyncMock(side_effect=ApiFailure("read input", "unavailable", response=HttpResponse(503, (), b"")))
            scenario.intake.can_retry_read = Mock(return_value=True)
            failure = StatusPublishError()
            scenario.pace = AsyncMock()
            with patch("magnet_provider.provider_status._replace_status", side_effect=failure), self.assertLogs("magnet_provider", logging.INFO) as logs:
                with self.assertRaises(StatusPublishError) as caught:
                    await scenario.run()
            self.assertIs(caught.exception, failure)
            self.assertIn("provider_intake_read_failed", logs.records[0].getMessage())
            scenario.pace.assert_not_awaited()
            self.assertEqual(scenario.controllers, [])


    async def test_processor_outage_precedes_failed_status_projection(
        self,
    ) -> None:
        effects: list[object] = []
        event_logging = Mock(spec=ProviderEventLogging)
        event_logging.emit.side_effect = effects.append
        status_board = _ready_status_board()
        pace = AsyncMock()

        def fail_status(_path: Path, status: str) -> None:
            effects.append(("status", status))
            raise StatusPublishError()

        with patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=fail_status,
        ), self.assertRaises(StatusPublishError):
            await _processor_readiness.wait_for_processor_ready(
                _running_lane_for_processor(),
                event_logging=event_logging,
                starts_unavailable=True,
                status_board=status_board,
                pace=pace,
            )

        self.assertEqual(
            effects,
            [
                _events.AnalysisProcessorUnavailable(
                    implementation_ref=_ADMISSION_IDENTITY.implementation_ref,
                    analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                ),
                ("status", "unready:processor"),
            ],
        )
        pace.assert_not_awaited()

    async def test_admission_failure_uses_its_traversal_policy(self) -> None:
        first_outage = Mock()
        first_invalid = Mock()
        second_outage = Mock()
        second_invalid = Mock()
        loaded = ProviderEventLogging.load()
        first_policy = ProviderEventLogging(
            _destinations={
                **loaded._destinations,
                _events.JobFeedUnavailable: first_outage,
                _events.JobFeedInvalid: first_invalid,
            }
        )
        loaded = ProviderEventLogging.load()
        second_policy = ProviderEventLogging(
            _destinations={
                **loaded._destinations,
                _events.JobFeedUnavailable: second_outage,
                _events.JobFeedInvalid: second_invalid,
            }
        )
        provider = _FeedClient((_feed_failure(), JobPage(_ADMISSION_IDENTITY.analysis_kind_ref, False, (_selection("job:z"), _selection("job:a")), None)))

        with patch(
            "magnet_provider.analysis_lane_service.ProviderEventLogging.load",
            side_effect=(first_policy, second_policy),
        ), patch("magnet_provider.provider_status._replace_status"):
            exit_code = await _admit_serially(
                **_admission_arguments(
                    provider,
                    asyncio.Event(),
                    Path("/unused"),
                    AsyncMock(return_value=False),
                )
            )

        self.assertEqual(exit_code, 1)
        first_outage.assert_called_once()
        first_invalid.assert_not_called()
        second_outage.assert_not_called()
        second_invalid.assert_called_once()
        self.assertEqual(
            _event_message_facts(second_invalid.call_args.args[0]),
            {
                "provider_event": "job_feed_invalid",
                "error.reason": "invalid_job_order",
            },
        )

    async def test_fatal_status_failure_preserves_classification(self) -> None:
        failure = _feed_failure()
        statuses: list[str] = []

        def publish(_path: Path, status: str) -> None:
            statuses.append(status)
            if status == "unready:fatal":
                raise StatusPublishError()

        with self.assertLogs("magnet_provider", logging.INFO) as logs, patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=publish,
        ):
            exit_code = await _admit_serially(
                **_admission_arguments(
                    _FeedClient((failure,), retryable=False),
                    asyncio.Event(),
                    Path("/unused"),
                    AsyncMock(),
                )
            )

        self.assertEqual(exit_code, 1)
        self.assertIn("StatusPublishError", _logged_event(logs.records[-1])[1]["detail"])
        self.assertEqual(statuses, ["unready:server_a", "unready:fatal"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                ("INFO", {"provider_event": "provider_intake_read_failed", "operation": "jobs",
                          "implementation_ref": _ADMISSION_IDENTITY.implementation_ref, "detail": ANY}),
                (
                    "INFO",
                    {
                        "provider_event": "fatal_run",
                        "implementation_ref": _ADMISSION_IDENTITY.implementation_ref,
                        "error.reason": (
                            "provider_feed_read_failed"
                        ),
                    },
                ),
                ("INFO", {"provider_event": "status_publish_failed", "detail": ANY}),
            ],
        )

    async def test_unexpected_admission_failure_hides_private_text(self) -> None:
        provider = Mock()
        provider.jobs = AsyncMock(
            side_effect=RuntimeError("private input and remote response")
        )

        with self.assertLogs("magnet_provider", logging.INFO) as logs, patch(
            "magnet_provider.provider_status._replace_status"
        ) as publish:
            exit_code = await _admit_serially(
                **_admission_arguments(
                    provider,
                    asyncio.Event(),
                    Path("/unused"),
                    AsyncMock(),
                )
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(publish.call_args_list[-1].args[1], "unready:fatal")
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("WARNING", {"provider_event": "unexpected_internal_exception", "detail": ANY})],
        )
        self.assertNotIn("private input and remote response", logs.output[0])
        self.assertIn("RuntimeError", logs.output[0])

    async def test_input_diagnostic_failure_reaches_outer_renderer_without_private_content(self):
        selection = _selection("job:first")
        facts = selection.input
        page = canonical_json_bytes({
            "schema_id": "nmr.provider.jobs.list.response.v1",
            "analysis_kind_ref": selection.analysis_kind_ref,
            "has_provider_execution_attempt": False, "next_cursor": None,
            "jobs": [{"job_ref": facts.job_ref, "analysis_kind_ref": selection.analysis_kind_ref,
                      "created_at": "2026-07-17T01:00:00Z", "input_schema_id": facts.input_schema_id,
                      "input_fingerprint": facts.input_fingerprint, "input_byte_length": facts.input_byte_length}],
        })

        class Transport:
            retirement_confirmed = True
            pending_owner = None
            last_failure = None
            retired = False

            async def exchange(self, request, *, maximum_bytes, owner):
                self.assert_owner(owner)
                return HttpResponse(200 if request.url.path == "/provider/v1/jobs" else 500, (
                    (b"content-type", b"application/json"), (b"cache-control", b"no-store"),
                    (b"nmr-api-topology", b"dev-local"), (b"x-request-id", b"request:input-failure"),
                    (b"retry-after", b"120"),
                ), page if request.url.path == "/provider/v1/jobs" else b"private-response-marker")

            async def retire(self, *, owner):
                self.assert_owner(owner)
                self.retired = True

            def assert_owner(self, owner):
                if owner is not intake:
                    raise AssertionError("Intake owner changed")

        transport = Transport()
        credential = _signing_credential()
        intake = ProviderAPI(SigningIdentity(
            "https://nmr.example", credential.credential_ref, credential.private_key,
        ), transport, expected_topology="dev-local")
        client = Mock(start_attempt=AsyncMock())
        processor = _ReadyProcessor()
        processor.create_session = Mock()
        loaded = ProviderEventLogging.load()

        def fail_report(_event):
            self.assertTrue(transport.retired)
            raise PermissionError(13, "private-sink-marker", "/private/sink-path")

        event_logging = ProviderEventLogging(_destinations={
            **loaded._destinations, _events.ProviderIntakeReadFailed: fail_report,
        })
        with patch.object(ProviderEventLogging, "load", return_value=event_logging), patch(
            "magnet_provider.provider_status._replace_status",
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _admit_serially(
                lane=_running_lane_for_processor(processor), new_attempt_api=Mock(return_value=client), new_delivery_client=Mock(), intake_api=intake,
                status_board=_ready_status_board(), forced_shutdown=asyncio.Event(), pace=AsyncMock(),
                claims=AttemptClaims.live(), retain_controller=Mock(),
            )
        self.assertEqual(result, 1)
        message = "\n".join(record.getMessage() for record in logs.records)
        self.assertIn("unexpected_internal_exception", message)
        self.assertIn('"status": 500', message)
        self.assertIn("request:input-failure", message)
        self.assertIn('"errno": 13', message)
        self.assertIn('"retry_after_seconds": 120.0', message)
        for private in ("private-response-marker", "private-sink-marker", "/private/sink-path"):
            self.assertNotIn(private, message)
        client.start_attempt.assert_not_awaited()
        processor.create_session.assert_not_called()


class AnalysisLaneServiceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def test_owner_is_published_before_activation_callback_starts(self) -> None:
        runtime = _ready_runtime()
        configured = _configured_e01_lane()
        resources = AnalysisLaneService(configured=configured)
        processor = _TrackingProcessor(
            configured.implementation.identity.analysis_kind_ref,
            ready=True,
        )

        def activate_callback(owner: AnalysisRuntimeOwner) -> object:
            self.assertIs(owner, runtime)
            self.assertIs(resources._runtime_owner, runtime)
            return processor

        activate = Mock(side_effect=activate_callback)
        prepared = _prepared_activation(runtime, activate)
        with patch(
            "magnet_provider.analysis_lane_service._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ):
            lane = resources.activate(_signing_credential())

        self.assertIs(lane.runtime_owner, runtime)
        self.assertIs(resources._runtime_owner, runtime)
        self.assertIs(lane.processor, processor)
        activate.assert_called_once_with(runtime)

    async def test_activation_failure_leaves_owner_published_for_cleanup(self) -> None:
        runtime = _ready_runtime()
        configured = _configured_e01_lane()
        resources = AnalysisLaneService(configured=configured)
        failure = RuntimeError("private activation defect")
        prepared = _prepared_activation(
            runtime,
            Mock(side_effect=failure),
        )

        with patch(
            "magnet_provider.analysis_lane_service._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ), self.assertLogs("magnet_provider", level="ERROR"), self.assertRaises(
            RuntimeError
        ) as raised:
            resources.activate(_signing_credential())

        self.assertIs(raised.exception, failure)
        self.assertIs(resources._runtime_owner, runtime)
        await resources.aclose()
        runtime.aclose.assert_awaited_once_with()


class AnalysisLaneIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_processor_unavailability_does_not_block_another_lane(self):
        first, second = _multi_implementation_product().implementations
        stop, forced = asyncio.Event(), asyncio.Event()
        processor_waiting, second_selected = asyncio.Event(), asyncio.Event()
        unavailable = _TrackingProcessor(first.identity.analysis_kind_ref, ready=False)
        available = _TrackingProcessor(second.identity.analysis_kind_ref, ready=True)
        selection = _selection_for_implementation(second, "job:second")

        async def pace(interrupt, _interval):
            self.assertIs(interrupt, stop)
            processor_waiting.set()
            await stop.wait()
            return True

        async def selected(chosen, **arguments):
            lane = arguments["lane"]
            self.assertIs(chosen, selection)
            self.assertEqual(lane.identity.implementation_ref, second.identity.implementation_ref)
            self.assertIs(lane.processor, available)
            await processor_waiting.wait()
            second_selected.set()
            return _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL

        with tempfile.TemporaryDirectory() as directory:
            board = ProviderStatusBoard(Path(directory)/"status", (first.identity.implementation_ref, second.identity.implementation_ref), stop)
            operations = (
                _lane_admission_operation(first, unavailable, object(), board, forced),
                _lane_admission_operation(second, available, _completion_feed(selection), board, forced),
            )
            with patch("magnet_provider.controller.run_selected_job", side_effect=selected) as run:
                result = await _run_collection_until(pace, operations, stop, processor_waiting, second_selected)
        self.assertEqual(result, 0)
        run.assert_awaited_once()
        self.assertGreaterEqual(unavailable.readiness_checks, 1)
        self.assertGreaterEqual(available.readiness_checks, 1)


    async def test_waiting_selected_job_does_not_block_another_lane(self):
        first, second = _multi_implementation_product().implementations
        stop, forced = asyncio.Event(), asyncio.Event()
        analysis_waiting, second_selected = asyncio.Event(), asyncio.Event()
        first_processor = _TrackingProcessor(first.identity.analysis_kind_ref, ready=True)
        second_processor = _TrackingProcessor(second.identity.analysis_kind_ref, ready=True)
        first_selection = _selection_for_implementation(first, "job:first")
        second_selection = _selection_for_implementation(second, "job:second")

        async def pace(interrupt, _interval):
            self.assertIs(interrupt, stop)
            await stop.wait()
            return True

        async def selected(selection, **arguments):
            lane = arguments["lane"]
            if lane.identity.implementation_ref == first.identity.implementation_ref:
                self.assertIs(selection, first_selection)
                self.assertIs(lane.processor, first_processor)
                arguments["status_board"].set_analysis_available(lane.identity.implementation_ref, False)
                analysis_waiting.set()
                await stop.wait()
                return _controller.SelectedJobDisposition.EXIT_SUCCESS
            self.assertIs(selection, second_selection)
            self.assertIs(lane.processor, second_processor)
            await analysis_waiting.wait()
            second_selected.set()
            return _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL

        with tempfile.TemporaryDirectory() as directory:
            board = ProviderStatusBoard(Path(directory)/"status", (first.identity.implementation_ref, second.identity.implementation_ref), stop)
            operations = (
                _lane_admission_operation(first, first_processor, _completion_feed(first_selection), board, forced),
                _lane_admission_operation(second, second_processor, _completion_feed(second_selection), board, forced),
            )
            with patch("magnet_provider.controller.run_selected_job", side_effect=selected) as run:
                result = await _run_collection_until(pace, operations, stop, analysis_waiting, second_selected)
        self.assertEqual(result, 0)
        self.assertEqual(run.await_count, 2)
        self.assertGreaterEqual(second_processor.readiness_checks, 1)


    async def test_feed_unavailability_does_not_block_another_lane(self) -> None:
        product = _multi_implementation_product()
        first, second = (item for item in product.implementations)
        stop = asyncio.Event()
        forced_shutdown = asyncio.Event()
        feed_waiting = asyncio.Event()
        second_polled = asyncio.Event()

        first_processor = _TrackingProcessor(
            first.identity.analysis_kind_ref, ready=True
        )
        second_processor = _TrackingProcessor(
            second.identity.analysis_kind_ref, ready=True
        )
        first_feed = _FeedClient((_feed_failure(),))
        second_feed = _FeedClient(())

        async def pace(
            interrupt: asyncio.Event | None, _interval: float
        ) -> bool:
            self.assertIs(interrupt, stop)
            feed_waiting.set()
            await stop.wait()
            return True

        async def read_second_feed(**arguments: object) -> JobPage:
            await feed_waiting.wait()
            self.assertEqual(
                arguments,
                {
                    "analysis_kind_ref": second.identity.analysis_kind_ref,
                    "has_provider_execution_attempt": False,
                    "limit": 50,
                    "cursor": None,
                    "owner": second_feed,
                },
            )
            second_polled.set()
            await stop.wait()
            return JobPage(analysis_kind_ref=second.identity.analysis_kind_ref,
                has_provider_execution_attempt=False,
                jobs=(),
                next_cursor=None,
            )

        second_feed.jobs = AsyncMock(side_effect=read_second_feed)
        with tempfile.TemporaryDirectory() as directory:
            status_board = ProviderStatusBoard(
                Path(directory) / "status",
                tuple(
                    item.identity.implementation_ref
                    for item in product.implementations
                ),
                stop,
            )
            operations = (
                _lane_admission_operation(
                    first,
                    first_processor,
                    first_feed,
                    status_board,
                    forced_shutdown,
                ),
                _lane_admission_operation(
                    second,
                    second_processor,
                    second_feed,
                    status_board,
                    forced_shutdown,
                ),
            )
            result = await _run_collection_until(
                pace, operations, stop, feed_waiting, second_polled
            )
            self.assertEqual(
                (Path(directory) / "status").read_bytes(),
                b"unready:server_a\n",
            )

        self.assertEqual(result, 0)
        self.assertEqual(first_feed.reads, 1)
        second_feed.jobs.assert_awaited_once()

    async def test_waiting_selected_job_with_hold_status_does_not_block_another_lane(self):
        from magnet_provider.provider_status import ProviderHoldStatus

        first, second = _multi_implementation_product().implementations
        stop, forced = asyncio.Event(), asyncio.Event()
        hold_published, second_polled = asyncio.Event(), asyncio.Event()
        first_processor = _TrackingProcessor(first.identity.analysis_kind_ref, ready=True)
        second_processor = _TrackingProcessor(second.identity.analysis_kind_ref, ready=True)
        selection = _selection_for_implementation(first, "job:first")
        second_feed = _FeedClient(())

        async def selected(chosen, **arguments):
            lane = arguments["lane"]
            self.assertIs(chosen, selection)
            self.assertEqual(lane.identity.implementation_ref, first.identity.implementation_ref)
            self.assertIs(lane.processor, first_processor)
            arguments["status_board"].set_hold(
                implementation_ref=lane.identity.implementation_ref, status=ProviderHoldStatus.FEED_CAPACITY,
            )
            hold_published.set()
            await stop.wait()
            return _controller.SelectedJobDisposition.EXIT_FAILURE

        async def poll_after_hold(**arguments):
            await hold_published.wait()
            self.assertEqual(arguments["analysis_kind_ref"], second.identity.analysis_kind_ref)
            self.assertIs(arguments["owner"], second_feed)
            self.assertIs(arguments["has_provider_execution_attempt"], False)
            second_polled.set()
            await stop.wait()
            return JobPage(second.identity.analysis_kind_ref, False, (), None)

        second_feed.jobs = AsyncMock(side_effect=poll_after_hold)
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory)/"status"
            board = ProviderStatusBoard(status_path, (first.identity.implementation_ref, second.identity.implementation_ref), stop)
            operations = (
                _lane_admission_operation(first, first_processor, _completion_feed(selection), board, forced),
                _lane_admission_operation(second, second_processor, second_feed, board, forced),
            )
            pace = AsyncMock(side_effect=AssertionError("Pacing was not expected"))
            with patch("magnet_provider.controller.run_selected_job", side_effect=selected) as run:
                result = await _run_collection_until(pace, operations, stop, hold_published, second_polled)
            self.assertEqual(status_path.read_bytes(), b"unready:feed_capacity\n")
        self.assertEqual(result, 1)
        run.assert_awaited_once()
        pace.assert_not_awaited()
        second_feed.jobs.assert_awaited_once()


def _v1_2_preparation_failure(
    reader: Mock,
) -> AnalysisImplementationPreparationStartupError:
    with patch(
        "magnet_provider.analysis_lane_service._load_failure_policy",
        return_value=_FIXTURE_FAILURE_POLICY,
    ), patch(
        "magnet_provider.analysis_implementation.read_bounded_regular_file",
        new=reader,
    ):
        try:
            _prepare_lane_activation(
                _configured_e01_lane(),
                _signing_credential(),
            )
        except AnalysisImplementationPreparationStartupError as error:
            return error
    raise AssertionError("implementation preparation unexpectedly succeeded")


class _FeedClient:
    def __init__(self, pages, *, retryable=True):
        self._pages = iter(pages)
        self.reads = 0
        self.views = []
        self.retryable = retryable
        self.last_failure = None
        self.retired = False

    async def jobs(self, *, analysis_kind_ref, has_provider_execution_attempt, limit, cursor, owner):
        if owner is not self:
            raise AssertionError("Discovery changed its intake owner")
        self.reads += 1
        self.views.append(has_provider_execution_attempt)
        page = next(self._pages)
        if type(page) is ApiFailure:
            self.last_failure = page
            self.retired = False
            raise page
        if page.analysis_kind_ref != analysis_kind_ref or page.has_provider_execution_attempt is not has_provider_execution_attempt:
            raise AssertionError("Scripted discovery page differs from requested kind/view")
        return page

    async def retire(self, *, owner):
        if owner is not self:
            raise AssertionError("Discovery retirement changed its intake owner")
        self.retired = True

    def can_retry_job_discovery(self, failure):
        if failure is not self.last_failure or not self.retired:
            raise AssertionError("Discovery recovery was consulted before retirement")
        return self.retryable


def _feed_failure():
    return ApiFailure("list Jobs", "Scripted unavailable response", response=HttpResponse(503, (), b""))


class _ExecutionForbiddenProcessor:
    def create_session(self, *, authority, report_availability, wait_before_retry):
        raise AssertionError("Scientific session construction was not expected")


class _CloseOwner:
    def __init__(
        self,
        closed_event: asyncio.Event | None = None,
    ) -> None:
        self._closed_event = closed_event
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        if self._closed_event is not None:
            self._closed_event.set()

    async def interrupt(self) -> None:
        await self.aclose()


class _ReadyProcessor(_ExecutionForbiddenProcessor):
    analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

    def __init__(self, readiness: tuple[bool, ...] = (True,)) -> None:
        self._readiness = iter(readiness)
        self.readiness_checks = 0

    async def ensure_ready(self) -> bool:
        self.readiness_checks += 1
        return next(self._readiness)


class _TrackingProcessor(_ExecutionForbiddenProcessor):
    def __init__(self, analysis_kind_ref: str, *, ready: bool) -> None:
        self.analysis_kind_ref = analysis_kind_ref
        self.ready = ready
        self.readiness_checks = 0
        self.first_readiness = asyncio.Event()
        self.second_readiness = asyncio.Event()

    async def ensure_ready(self) -> bool:
        self.readiness_checks += 1
        if self.readiness_checks == 1:
            self.first_readiness.set()
        if self.readiness_checks == 2:
            self.second_readiness.set()
        return self.ready


def _running_lane_for_processor(
    processor: object | None = None,
    policy: AnalysisLanePolicy | None = None,
) -> RunningAnalysisLane:
    if processor is None:
        processor = _ReadyProcessor()
    return RunningAnalysisLane(
        configured=_lane_spec(
            E01_IMPLEMENTATION,
            _lane_policy() if policy is None else policy,
            Mock(),
        ),
        authority=_authority(),
        runtime_owner=_CloseOwner(),
        processor=processor,
    )


def _running_lane_for_static_implementation(
    implementation: AnalysisImplementation,
    processor: object,
) -> RunningAnalysisLane:
    return RunningAnalysisLane(
        configured=_lane_spec(implementation, _lane_policy(), Mock()),
        authority=_fixture_authority(implementation),
        runtime_owner=_CloseOwner(),
        processor=processor,
    )


def _admission_operation(
    lane: RunningAnalysisLane,
    provider_client: object,
    status_board: ProviderStatusBoard,
    forced_shutdown: asyncio.Event,
) -> _TestLaneOperation:
    async def run(pace: _TestPace) -> int:
        return await _admit_serially(
            lane=lane, intake_api=provider_client,
            new_attempt_api=Mock(side_effect=AssertionError("Attempt allocation was not expected")),
            new_delivery_client=Mock(side_effect=AssertionError("Delivery allocation was not expected")),
            status_board=status_board, forced_shutdown=forced_shutdown, pace=pace,
            claims=AttemptClaims.live(), retain_controller=Mock(),
        )

    return run


def _lane_admission_operation(
    implementation: AnalysisImplementation,
    processor: object,
    provider_client: object,
    status_board: ProviderStatusBoard,
    forced_shutdown: asyncio.Event,
) -> tuple[str, _TestLaneOperation]:
    lane = _running_lane_for_static_implementation(implementation, processor)
    return (
        lane.identity.implementation_ref,
        _admission_operation(
            lane, provider_client, status_board, forced_shutdown
        ),
    )


async def _run_collection_until(
    pace: _TestPace,
    operations: tuple[tuple[str, _TestLaneOperation], ...],
    stop: asyncio.Event,
    *observations: asyncio.Event,
) -> int:
    collection = asyncio.create_task(
        _run_lane_operations(pace, operations=operations, stop_event=stop)
    )
    try:
        for observation in observations:
            await asyncio.wait_for(observation.wait(), 1)
    finally:
        stop.set()
        await _join_test_task(collection)
    return collection.result()


async def _run_lane_operations(
    pace: _TestPace,
    *,
    operations: tuple[tuple[str, _TestLaneOperation], ...],
    stop_event: asyncio.Event,
) -> int:
    outcomes: list[int] = []

    async def run(operation: _TestLaneOperation) -> None:
        outcome = await operation(pace)
        if not stop_event.is_set():
            raise _LaneOperationExitedEarly
        outcomes.append(outcome)

    async with asyncio.TaskGroup() as tasks:
        for key, operation in operations:
            tasks.create_task(run(operation), name=f"analysis-lane-test:{key}")
    return 1 if any(outcome != 0 for outcome in outcomes) else 0


def _logged_event(record: logging.LogRecord) -> tuple[str, dict[str, object]]:
    return (
        record.levelname,
        _event_message_facts(record.getMessage()),
    )


def _event_message_facts(message: str) -> dict[str, object]:
    fields = []
    field_start = 0
    quote = None
    escaped = False
    index = 0
    while index < len(message):
        character = message[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
        elif character in "'\"":
            quote = character
        elif message.startswith("; ", index):
            fields.append(message[field_start:index])
            field_start = index + 2
            index += 1
        index += 1
    fields.append(message[field_start:])
    return {
        name: ast.literal_eval(value)
        for field in fields
        for name, value in (field.split("=", 1),)
    }


def _fixture_implementation() -> AnalysisImplementation:
    return AnalysisImplementation(
        identity=_FIXTURE_IDENTITY,
        runner_requirement=None,
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy_path=Path("/fixture.failure-policy.toml"),
        parse_failure_policy=Mock(return_value=_FIXTURE_FAILURE_POLICY),
        hello_description_path=Path("/fixture/hello.md"),
        prepare=Mock(),
    )


def _prepared_activation(
    runtime: object,
    activate_owner: object,
    *,
    construct_owner: object | None = None,
) -> PreparedRuntimeActivation:
    constructor = construct_owner
    if constructor is None:
        constructor = Mock(return_value=runtime)
    return PreparedRuntimeActivation(
        construct_owner=cast(Callable[[], object], constructor),
        activate_owner=cast(
            Callable[[AnalysisRuntimeOwner], object], activate_owner
        ),
    )


def _configured_e01_lane() -> ConfiguredAnalysisLane:
    lane, = _LANE_SERVICE_PRODUCT.configure(_CONFIG.encode("utf-8")).lanes
    return lane


def _multi_implementation_product() -> ProviderProduct:
    first = _unopened_implementation()
    second = replace(
        _unopened_implementation(),
        identity=AnalysisImplementationIdentity(
            "fixture_two",
            "fixture_two_analysis",
        ),
    )
    return ProviderProduct(
        product_id="multi_fixture",
        implementations=(first, second),
        decode_policy=Mock(),
    )


def _unopened_implementation() -> AnalysisImplementation:
    return _fixture_implementation()


def _ready_runtime() -> Mock:
    runtime = Mock()
    runtime.interrupt = AsyncMock()
    runtime.aclose = AsyncMock()
    return runtime


def _fixture_authority(implementation: AnalysisImplementation) -> RunAuthority:
    generation = RunGenerationIdentity(
        provider_ref="provider:nmr-core",
        analysis_kind_ref=implementation.identity.analysis_kind_ref,
        generation_id="fixture-generation",
        scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
    )
    return RunAuthority(
        generation=generation,
        result_schema_id=implementation.result_schema_id,
        maximum_result_bytes=implementation.maximum_result_bytes,
        failure_policy=_FIXTURE_FAILURE_POLICY,
    )


def _generation() -> RunGenerationIdentity:
    return RunGenerationIdentity(
        provider_ref="provider:nmr-core",
        analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
        generation_id="test-generation",
        scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
    )


def _authority() -> RunAuthority:
    return RunAuthority(
        generation=_generation(),
        result_schema_id=E01_IMPLEMENTATION.result_schema_id,
        maximum_result_bytes=E01_IMPLEMENTATION.maximum_result_bytes,
        failure_policy=E01_IMPLEMENTATION.parse_failure_policy(
            E01_IMPLEMENTATION.failure_policy_path.read_bytes()
        ),
    )


def _selection(job_ref: str) -> DiscoveredJob:
    return DiscoveredJob(
        input=FeedInputFacts(
            job_ref=job_ref,
            input_schema_id="nmr.job.specification.text.v1",
            input_fingerprint="sha256:" + "a" * 64,
            input_byte_length=10,
        ),
        analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
        created_at=datetime(2026, 7, 17, 1, tzinfo=UTC),
    )


def _selection_for_implementation(
    implementation: AnalysisImplementation,
    job_ref: str,
) -> DiscoveredJob:
    return replace(
        _selection(job_ref),
        analysis_kind_ref=implementation.identity.analysis_kind_ref,
    )


def _completion_feed(selection: DiscoveredJob) -> _FeedClient:
    return _FeedClient(
        (
            JobPage(analysis_kind_ref=selection.analysis_kind_ref,
                has_provider_execution_attempt=False,
                jobs=(selection,),
                next_cursor=None,
            ),
            JobPage(analysis_kind_ref=selection.analysis_kind_ref,
                has_provider_execution_attempt=False,
                jobs=(),
                next_cursor=None,
            ),
        )
    )


async def _join_test_task(task: asyncio.Task[object]) -> object:
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=1)
    except TimeoutError:
        task.cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        raise


def _admission_arguments(
    provider: _FeedClient, stop: asyncio.Event, status: Path, pace: object,
    *, analysis_processor: object | None = None,
    policy: AnalysisLanePolicy | None = None,
) -> dict[str, object]:
    return {
        "lane": _running_lane_for_processor(analysis_processor, policy),
        "new_attempt_api": Mock(side_effect=AssertionError("Attempt allocation was not expected")),
        "new_delivery_client": Mock(side_effect=AssertionError("Delivery allocation was not expected")),
        "intake_api": provider, "status_board": _status_board(status, stop),
        "forced_shutdown": asyncio.Event(), "pace": pace,
        "claims": AttemptClaims.live(), "retain_controller": Mock(),
    }


def _status_board(
    path: Path = Path("/unused"),
    stop_event: asyncio.Event | None = None,
) -> ProviderStatusBoard:
    return ProviderStatusBoard(
        path,
        (_ADMISSION_IDENTITY.implementation_ref,),
        asyncio.Event() if stop_event is None else stop_event,
    )


def _ready_status_board(
    path: Path = Path("/unused"),
    stop_event: asyncio.Event | None = None,
) -> ProviderStatusBoard:
    board = _status_board(path, stop_event)
    with patch("magnet_provider.provider_status._replace_status"):
        board.set_processor_ready(
            _ADMISSION_IDENTITY.implementation_ref, True
        )
        board.set_feed_available(_ADMISSION_IDENTITY.implementation_ref, True)
    return board


def _lane_spec(
    implementation: AnalysisImplementation,
    policy: AnalysisLanePolicy,
    prepare: Callable[[], PreparedRuntimeActivation],
) -> ConfiguredAnalysisLane:
    return ConfiguredAnalysisLane(
        replace(implementation, prepare=prepare),
        policy,
    )


def _lane_policy() -> AnalysisLanePolicy:
    return AnalysisLanePolicy(
        generation_id="test-generation",
        generation_scope=CreatedAtWindow(datetime(2026, 7, 17, tzinfo=UTC)),
        feed_page_size=50,
        feed_maximum_pages=2,
        operational_poll_interval_seconds=5,
        maximum_cancellation_observation_gap_seconds=90,
        analysis_unavailable_initial_retry_interval_seconds=5,
        analysis_unavailable_maximum_retry_interval_seconds=60,
    )


def _signing_credential() -> ProviderCredential:
    return ProviderCredential(
        profile="run",
        provider_ref="provider:nmr-core",
        credential_ref="credential:run-nmr-core-ed25519",
        private_key=Ed25519PrivateKey.generate(),
    )


_CONFIG = """\
schema_id = "magnet.provider.process.config.v1-7"
product_id = "lane_service_fixture"

[signing_identity]
profile = "run"
provider_ref = "provider:nmr-core"
credential_ref = "credential:run-nmr-core-ed25519"

[server_a]
origin = "https://api.example.test"
proxy_socket = "/run/provider-api/proxy.sock"
http_io_timeout_seconds = 30
retirement_seconds = 3
topology = "dev-local"

[shutdown]
drain_timeout_seconds = 330

[hello]
display_name = "Fixture provider"
description = "Fixture service"
publication_interval_seconds = 60

[delivery]
socket_path = "/run/provider-delivery/api.sock"
socket_group_id = 65531
exchange_seconds = 30
retirement_seconds = 5

[implementations.e01]
operational_poll_interval_seconds = 5

[implementations.e01.run_generation]
id = "test-generation"
not_before = 2026-07-17T00:00:00Z

[implementations.e01.feed]
page_size = 50
maximum_pages = 2

[implementations.e01.attempt_observation]
maximum_gap_seconds = 90

[implementations.e01.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""


def _ready_live_scenario(scenario):
    scenario.status.set_processor_ready("fixture", True)
    scenario.status.set_feed_available("fixture", True)


def _fail_ready(status, failure):
    if status == "ready":
        raise failure


def _prepare_with_availability_recovery(scenario, test, *, fault=None):
    original = scenario.processor.create_session

    def create_session(**settings):
        session = original(**settings)
        prepare = session.prepare

        async def recover(acknowledged, instructions, *, report_condition):
            test.assertTrue(await settings["report_availability"](False))
            test.assertTrue(await settings["report_availability"](True))
            if fault is not None:
                raise fault
            return await prepare(acknowledged, instructions, report_condition=report_condition)

        session.prepare = AsyncMock(side_effect=recover)
        return session

    scenario.processor.create_session = create_session
