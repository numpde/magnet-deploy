"""Prove one analysis lane's activation, admission, recovery, and hold lifecycle."""


from __future__ import annotations

from types import SimpleNamespace


import ast


import asyncio


from base64 import b64encode


from collections.abc import Awaitable, Callable


from contextlib import ExitStack


from dataclasses import replace


from datetime import UTC, datetime


from hashlib import sha256


import io


import json


import logging


from pathlib import Path


import signal


import subprocess


import sys


import tempfile


import unittest


from typing import cast


from unittest.mock import ANY, AsyncMock, call, Mock, patch, sentinel


import httpx

import magnet_provider.analysis_processor_readiness as _processor_readiness
import magnet_provider.controller as _controller
import magnet_provider.provider_events as _events
from magnet_provider.attempt_ownership import ProviderAttemptOwnership


from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisOutcome,
    AnalysisRequest,
    RunAuthority,
)

from magnet_provider.attempt_outcome import (
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    prepare_attempt_fail,
)


from provider_core.attempt_response import AttemptAdmission


from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    AnalysisImplementationPreparationError,
)


from magnet_provider.canonical_json import canonical_json_bytes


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


from magnet_provider.run_outcome import (
    TerminalHandoffAccepted,
    AttemptStateContradiction,
    AnalysisProcessorUnavailable,
    StartCommitUnresolved,
    AttemptExpired,
    AttemptObservationGapExpired,
    CompleteDeliveryUncertainty,
    ExistingInProgress,
    ExistingTerminal,
    FatalRunError,
    InputReadUnavailable,
    JobCancelled,
    SelectionNotAdmitted,
    StartConflict,
    StaleSelection,
    TerminalDeliveryEvidenceReason,
)
from magnet_provider.attempt_progress import AttemptProgressReporter


from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding


from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_IMPLEMENTATION,
)


from magnet_provider.analysis_runtime import (
    AnalysisRuntimeCleanupError,
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
)


from provider_core.job_feed import DiscoveredJob
from provider_core.job_feed import JobPage
from provider_core.api import ApiFailure, ProviderAPI
from provider_core.signing import SigningIdentity
from provider_core.transport import HttpResponse
from provider_core.job_input import VerifiedJobInput


from provider_core.job_input import RESPONSE_SCHEMA, FeedInputFacts


from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
)


from magnet_provider.provider_event_logging import ProviderEventLogging





from magnet_provider.provider_policy import AnalysisLanePolicy, ProviderSharedPolicy


from magnet_provider.provider_product import (
    ConfiguredProvider,
    DecodedProviderPolicy,
    ProviderProduct,
)


from magnet_provider.process_config_v1_6 import decode_provider_policy_v1_6


from magnet_provider.provider_status import (
    ProviderStatusBoard,
    StatusPublishError,
    _replace_status,
)


from provider_core.credential import (
    ProviderCredential,
)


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
    decode_policy=decode_provider_policy_v1_6,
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

    async def test_selected_job_does_not_enter_controller_while_cleanup_owns_attempt(
        self,
    ) -> None:
        lane = _running_lane_for_processor()
        selection = _selection("job:first")
        ownership = ProviderAttemptOwnership()
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection, lane.authority
        )
        self.assertTrue(ownership.claim(provider_attempt_key))

        run_one = AsyncMock()
        with patch("magnet_provider.controller.run_one", run_one):
            result = await _controller.run_selected_job(
                selection,
                lane=lane,
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(),
                attempt_ownership=ownership,
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        run_one.assert_not_awaited()
        self.assertFalse(ownership.claim(provider_attempt_key))
        ownership.release(provider_attempt_key)

    async def test_selected_job_owns_attempt_through_hold_projection(self) -> None:
        lane = _running_lane_for_processor()
        selection = _selection("job:first")
        ownership = ProviderAttemptOwnership()
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection, lane.authority
        )

        async def hold(*_args: object, **_kwargs: object) -> int:
            self.assertFalse(ownership.claim(provider_attempt_key))
            return 1

        with patch(
            "magnet_provider.controller.run_one",
            AsyncMock(return_value=StartConflict(provider_attempt_key)),
        ), patch(
            "magnet_provider.controller._lane_hold.hold_analysis_lane",
            side_effect=hold,
        ):
            result = await _controller.run_selected_job(
                selection,
                lane=lane,
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(),
                attempt_ownership=ownership,
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(result, _controller.SelectedJobDisposition.EXIT_FAILURE)
        self.assertTrue(ownership.claim(provider_attempt_key))
        ownership.release(provider_attempt_key)

    async def test_selected_job_cancellation_releases_attempt_ownership(
        self,
    ) -> None:
        lane = _running_lane_for_processor()
        selection = _selection("job:first")
        ownership = ProviderAttemptOwnership()
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection, lane.authority
        )
        entered = asyncio.Event()

        async def run_one(*_args: object, **_kwargs: object) -> object:
            entered.set()
            await asyncio.Event().wait()

        with patch("magnet_provider.controller.run_one", side_effect=run_one):
            task = asyncio.create_task(
                _controller.run_selected_job(
                    selection,
                    lane=lane,
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(),
                    attempt_ownership=ownership,
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )
            )
            await entered.wait()
            self.assertFalse(ownership.claim(provider_attempt_key))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertTrue(ownership.claim(provider_attempt_key))
        ownership.release(provider_attempt_key)

    async def test_replayed_in_progress_attempt_is_reported_and_skipped(
        self,
    ) -> None:
        lane = _running_lane_for_processor()
        selection = _selection("job:first")
        ownership = ProviderAttemptOwnership()
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection, lane.authority
        )
        outcome = ExistingInProgress(
            AttemptAdmission(
                execution_attempt_ref="execution_attempt:sha256:" + "3" * 64,
                job_ref="job:first", analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref, provider_ref="provider:nmr-core",
                state="in_progress", replayed=True, started_at=datetime(2026, 8, 11, tzinfo=UTC),
            )
        )

        with (
            self.assertLogs("magnet_provider", level="INFO") as logs,
            patch(
                "magnet_provider.controller.run_one",
                AsyncMock(return_value=outcome),
            ),
        ):
            result = await _controller.run_selected_job(
                selection,
                lane=lane,
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(),
                attempt_ownership=ownership,
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertTrue(ownership.claim(provider_attempt_key))
        ownership.release(provider_attempt_key)

        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {
                "provider_event": "attempt_active_replay_skipped",
                "selection.input.job_ref": "job:first",
                "provider_attempt_key": provider_attempt_key,
                "receipt.execution_attempt_ref": outcome.start_receipt.execution_attempt_ref,
                "started_at": "2026-08-11T00:00:00Z",
            })],
        )

    async def test_unresolved_start_releases_attempt_ownership(self) -> None:
        lane = _running_lane_for_processor()
        selection = _selection("job:first")
        ownership = ProviderAttemptOwnership()
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection, lane.authority
        )

        with patch(
            "magnet_provider.controller.run_one",
            AsyncMock(return_value=StartCommitUnresolved()),
        ):
            result = await _controller.run_selected_job(
                selection,
                lane=lane,
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(),
                attempt_ownership=ownership,
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertTrue(ownership.claim(provider_attempt_key))
        ownership.release(provider_attempt_key)

    async def test_unresolved_start_keeps_later_jobs_from_the_same_page(
        self,
    ) -> None:
        first = _selection("job:first")
        second = _selection("job:second")
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(first, second),
                    next_cursor=None,
                ),
            )
        )
        run_one = AsyncMock(
            side_effect=(
                StartCommitUnresolved(),
                AttemptObservationGapExpired(),
            )
        )

        with tempfile.TemporaryDirectory() as directory, patch(
            "magnet_provider.controller.run_one",
            run_one,
        ), patch("magnet_provider.provider_status._replace_status"):
            exit_code = await _admit_serially(
                **_admission_arguments(
                    provider,
                    asyncio.Event(),
                    Path(directory) / "status",
                    AsyncMock(),
                )
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            [call.args[0] for call in run_one.await_args_list],
            [first, second],
        )

    async def test_observation_gap_stops_without_reconciliation_hold(self) -> None:
        stop_event = asyncio.Event()
        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        terminal_events: list[str] = []
        hold = AsyncMock()
        report_hold = Mock()

        with patch(
            "magnet_provider.controller.run_one",
            AsyncMock(return_value=AttemptObservationGapExpired()),
        ), patch(
            "magnet_provider.controller._lane_hold.hold_analysis_lane",
            hold,
        ), patch(
            "magnet_provider.controller._lane_hold.report_analysis_lane_hold",
            report_hold,
        ):
            result = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(stop_event=stop_event),
                forced_shutdown=forced_shutdown,
                pace=AsyncMock(),
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(result, _controller.SelectedJobDisposition.EXIT_SUCCESS)
        self.assertTrue(stop_event.is_set())
        self.assertEqual(terminal_events, [])
        hold.assert_not_awaited()
        report_hold.assert_not_called()

    async def test_observation_gap_does_not_discard_a_control_failure(self) -> None:
        failure = StatusPublishError()

        async def gap_after_status_failure(
            *_args: object,
            **arguments: object,
        ) -> AttemptObservationGapExpired:
            report = arguments["report_analysis_availability"]
            self.assertFalse(await report(False))
            return AttemptObservationGapExpired()

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=gap_after_status_failure,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=failure,
        ):
            with self.assertRaises(StatusPublishError) as raised:
                await _controller.run_selected_job(
                    _selection("job:first"),
                    lane=_running_lane_for_processor(),
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(),
                    attempt_ownership=ProviderAttemptOwnership(),
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        self.assertIs(raised.exception, failure)

    async def test_selected_job_composes_one_control_owner(self) -> None:
        lane = _running_lane_for_processor()
        status_board = _ready_status_board()
        provider = object()
        forced_shutdown = asyncio.Event()
        pace = AsyncMock(return_value=False)
        selection = _selection("job:first")

        async def run_one(_selection: DiscoveredJob, **arguments: object) -> JobCancelled:
            self.assertIsInstance(arguments["event_logging"], ProviderEventLogging)
            self.assertIs(arguments["observation_api"], provider)
            self.assertEqual(arguments["implementation_ref"], lane.identity.implementation_ref)
            callbacks = (
                "report_attempt_observation_availability",
                "wait_before_attempt_observation",
                "report_analysis_availability",
                "wait_before_analysis_retry",
                "wait_before_start_retry",
                "wait_before_terminal_redelivery",
            )
            bound = [arguments[name] for name in callbacks]
            self.assertTrue(all(callable(callback) for callback in bound))
            self.assertEqual({getattr(callback, "__self__", None) for callback in bound}, {bound[0].__self__})
            return JobCancelled(
                provider_attempt_key="magnet-provider.v1:" + "1" * 64,
                execution_attempt_ref="execution_attempt:sha256:" + "2" * 64,
            )

        with (
            patch("magnet_provider.controller.run_one", side_effect=run_one) as run,
            patch("magnet_provider.provider_status._replace_status"),
        ):
            result = await _controller.run_selected_job(
                selection,
                lane=lane,
                observation_api=provider, progress_api=provider, intake_api=provider,
                status_board=status_board,
                forced_shutdown=forced_shutdown,
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        run.assert_awaited_once()
        self.assertIsInstance(
            run.call_args.kwargs["event_logging"], ProviderEventLogging
        )

    async def test_expired_attempt_reports_and_revalidates_before_continuing(
        self,
    ) -> None:
        effects: list[str] = []
        hold = AsyncMock()
        outcome = AttemptExpired(
            provider_attempt_key="magnet-provider.v1:" + "1" * 64,
            execution_attempt_ref="execution_attempt:sha256:" + "2" * 64,
        )
        loaded = ProviderEventLogging.load()
        event_logging = ProviderEventLogging(
            _destinations={
                **loaded._destinations,
                _events.AttemptExpired: lambda _message: effects.append(
                    "attempt_expired"
                ),
            }
        )

        with (
            patch(
                "magnet_provider.controller.run_one",
                AsyncMock(return_value=outcome),
            ),
            patch(
                "magnet_provider.controller.ProviderEventLogging.load",
                return_value=event_logging,
            ),
            patch(
                "magnet_provider.controller._lane_hold.hold_analysis_lane",
                hold,
            ),
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=lambda _path, value: effects.append(value),
            ),
        ):
            result = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(return_value=False),
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertEqual(
            effects,
            ["attempt_expired", "unready:processor", "ready"],
        )
        hold.assert_not_awaited()

    async def test_recovery_status_failure_preserves_analysis_outcome(
        self,
    ) -> None:
        terminal_outcome_reached = False

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            return False

        async def recovering_run(*_args: object, **kwargs: object) -> object:
            nonlocal terminal_outcome_reached
            report = kwargs["report_analysis_availability"]
            self.assertTrue(await report(False))
            self.assertTrue(await report(True))
            terminal_outcome_reached = True
            return _handoff_accepted()

        def publish(_path: Path, status: str) -> None:
            if status == "ready":
                raise StatusPublishError

        with (
            patch(
                "magnet_provider.controller.run_one",
                side_effect=recovering_run,
            ),
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ),
        ):
            with self.assertRaises(StatusPublishError):
                await _controller.run_selected_job(
                    _selection("job:first"),
                    lane=_running_lane_for_processor(),
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=pace,
                    attempt_ownership=ProviderAttemptOwnership(),
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        self.assertTrue(terminal_outcome_reached)

    async def test_retained_control_error_outranks_plain_process_fault(
        self,
    ) -> None:
        async def fail_after_status_error(
            *_args: object,
            **kwargs: object,
        ) -> object:
            report = kwargs["report_analysis_availability"]
            self.assertTrue(await report(False))
            self.assertTrue(await report(True))
            raise FatalRunError("analysis_processor_exception")

        def publish(_path: Path, status: str) -> None:
            if status == "ready":
                raise StatusPublishError

        hold = AsyncMock(side_effect=AssertionError("hold was not expected"))
        with (
            patch(
                "magnet_provider.controller.run_one",
                side_effect=fail_after_status_error,
            ),
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ),
            patch(
                "magnet_provider.controller._lane_hold.hold_analysis_lane",
                hold,
            ),
        ):
            with self.assertRaises(StatusPublishError):
                await _controller.run_selected_job(
                    _selection("job:first"),
                    lane=_running_lane_for_processor(),
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(return_value=False),
                    attempt_ownership=ProviderAttemptOwnership(),
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        hold.assert_not_awaited()

    async def test_cancellation_after_read_loss_does_not_report_recovery(
        self,
    ) -> None:
        statuses: list[str] = []
        pace_stops: list[asyncio.Event | None] = []

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            pace_stops.append(_stop)
            return False

        async def cancelled_run(*_args: object, **kwargs: object) -> object:
            report = kwargs["report_attempt_observation_availability"]
            wait = kwargs["wait_before_attempt_observation"]
            await report(False)
            await wait()
            return JobCancelled(
                provider_attempt_key="magnet-provider.v1:" + "1" * 64,
                execution_attempt_ref=(
                    "execution_attempt:sha256:" + "2" * 64
                ),
            )

        with (
            patch(
                "magnet_provider.controller.run_one",
                side_effect=cancelled_run,
            ),
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=lambda _path, value: statuses.append(value),
            ),
            self.assertLogs("magnet_provider", logging.INFO) as logs,
        ):
            outcome = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            outcome,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertEqual(
            statuses,
            ["unready:server_a", "unready:processor", "ready"],
        )
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {"provider_event": "attempt_observation_unavailable"},
                ),
                (
                    "INFO",
                    {
                        "provider_event": "job_cancelled",
                        "outcome.provider_attempt_key": (
                            "magnet-provider.v1:" + "1" * 64
                        ),
                        "outcome.execution_attempt_ref": (
                            "execution_attempt:sha256:" + "2" * 64
                        ),
                    },
                ),
            ],
        )
        self.assertEqual(pace_stops, [None])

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
                    SelectionNotAdmitted(),
                    SelectionNotAdmitted(),
                )
            )
            with patch(
                "magnet_provider.controller.run_one",
                scripted_run,
            ):
                exit_code = await _admit_serially(
                    **_admission_arguments(provider, stop, status, pace)
                )
        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.views, [False])
        self.assertEqual(scripted_run.await_count, 2)
        self.assertEqual(pace_calls, [5.0])

    async def test_processor_unavailability_waits_for_recovery_before_retry(
        self,
    ) -> None:
        selection = _selection("job:first")
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(selection,),
                    next_cursor=None,
                ),
            )
        )
        processor = _ReadyProcessor((True, False, True))
        stop = asyncio.Event()
        pace_count = 0

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            nonlocal pace_count
            pace_count += 1
            if pace_count == 3:
                stop.set()
                return True
            return False

        statuses: list[str] = []
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "status"

            def publish(path: Path, value: str) -> None:
                statuses.append(value)
                _replace_status(path, value)

            with (
                patch(
                    "magnet_provider.controller.run_one",
                    AsyncMock(
                        side_effect=(
                            AnalysisProcessorUnavailable(),
                            StaleSelection(),
                        )
                    ),
                ) as scripted_run,
                patch(
                    "magnet_provider.provider_status._replace_status",
                    side_effect=publish,
                ),
                self.assertLogs("magnet_provider", logging.INFO) as logs,
            ):
                exit_code = await _admit_serially(
                    **_admission_arguments(
                        provider,
                        stop,
                        status_path,
                        pace,
                        analysis_processor=processor,
                    )
                )
        self.assertEqual(exit_code, 0)
        self.assertEqual(scripted_run.await_count, 2)
        self.assertEqual(processor.readiness_checks, 3)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "analysis_processor_unavailable",
                        "implementation.identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "implementation.identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                    },
                )
            ],
        )
        self.assertEqual(
            statuses,
            ["unready:server_a", "ready", "unready:processor", "ready"],
        )

    async def test_stop_during_processor_recovery_does_not_republish_ready(
        self,
    ) -> None:
        stop = asyncio.Event()

        class StopDuringReadiness(_ExecutionForbiddenProcessor):
            analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

            async def ensure_ready(self) -> bool:
                stop.set()
                return True

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            return False

        statuses: list[str] = []
        with (
            patch(
                "magnet_provider.controller.run_one",
                new=AsyncMock(
                    return_value=AnalysisProcessorUnavailable()
                ),
            ),
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=lambda _path, value: statuses.append(value),
            ),
        ):
            exit_code = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(StopDuringReadiness()),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(stop_event=stop),
                forced_shutdown=asyncio.Event(),
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            exit_code,
            _controller.SelectedJobDisposition.EXIT_SUCCESS,
        )
        self.assertEqual(statuses, ["unready:processor"])

    async def test_terminal_recheck_preserves_server_outage_until_feed_recovers(
        self,
    ) -> None:
        first, second = _selection("job:first"), _selection("job:second")
        provider = _FeedClient(
            (
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(first, second),
                    next_cursor=None,
                ),
                JobPage(analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref,
                    has_provider_execution_attempt=False,
                    jobs=(),
                    next_cursor=None,
                ),
            )
        )
        stop = asyncio.Event()
        pace_count = 0
        statuses: list[str] = []
        test_case = self

        class TerminalRecoveryProcessor(_ExecutionForbiddenProcessor):
            analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

            def __init__(self) -> None:
                self.readiness_checks = 0

            async def ensure_ready(self) -> bool:
                self.readiness_checks += 1
                if self.readiness_checks == 2:
                    test_case.assertEqual(statuses[-1], "unready:processor")
                    return False
                return True


        processor = TerminalRecoveryProcessor()

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            nonlocal pace_count
            pace_count += 1
            if pace_count == 3:
                stop.set()
                return True
            return False

        scripted_run = AsyncMock(
            side_effect=(
                InputReadUnavailable(),
                _handoff_accepted("fail"),
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch(
                    "magnet_provider.controller.run_one",
                    scripted_run,
                ),
                patch(
                    "magnet_provider.provider_status._replace_status",
                    side_effect=lambda _path, value: statuses.append(value),
                ),
            ):
                exit_code = await _admit_serially(
                    **_admission_arguments(
                        provider,
                        stop,
                        Path(directory) / "status",
                        pace,
                        analysis_processor=processor,
                    )
                )
        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.views, [False, False])
        self.assertEqual(scripted_run.await_count, 2)
        self.assertEqual(processor.readiness_checks, 3)
        self.assertEqual(
            statuses,
            [
                "unready:server_a",
                "ready",
                "unready:server_a",
                "unready:processor",
                "unready:server_a",
                "ready",
            ],
        )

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
                "magnet_provider.controller.run_one",
                AsyncMock(
                    return_value=SelectionNotAdmitted()
                ),
            ) as run_one,
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ),
        ):
            exit_code = await _admit_serially(**arguments)

        self.assertEqual(exit_code, 1)
        self.assertEqual(provider.reads, 1)
        run_one.assert_awaited_once()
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
                "magnet_provider.controller.run_one",
                AsyncMock(
                    return_value=SelectionNotAdmitted()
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

    async def test_terminal_replay_reports_safe_evidence_and_continues(self) -> None:
        execution_attempt_ref = "execution_attempt:sha256:" + "0" * 64
        outcome = ExistingTerminal(
            AttemptAdmission(
                execution_attempt_ref=execution_attempt_ref,
                job_ref="job:first", analysis_kind_ref=_ADMISSION_IDENTITY.analysis_kind_ref, provider_ref="provider:nmr-core",
                state="succeeded", replayed=True, started_at=datetime(2026, 7, 17, tzinfo=UTC),
            )
        )
        with (
            self.assertLogs(
                "magnet_provider",
                level="INFO",
            ) as logs,
            patch(
                "magnet_provider.controller.run_one",
                AsyncMock(return_value=outcome),
            ),
        ):
            result = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(),
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "attempt_terminal_skipped",
                        "selection.input.job_ref": "job:first",
                        "provider_attempt_key": _controller._provider_attempt_key_for(
                            _selection("job:first"), _running_lane_for_processor().authority,
                        ),
                        "receipt.execution_attempt_ref": execution_attempt_ref,
                        "receipt.state": "succeeded", "receipt.replayed": True,
                        "started_at": "2026-07-17T00:00:00Z",
                    },
                )
            ],
        )

    async def test_selected_job_outage_is_reported_before_retry(self) -> None:
        statuses: list[str] = []
        pace_calls: list[tuple[asyncio.Event | None, float]] = []
        status_board = _ready_status_board()

        async def pace(stop: asyncio.Event | None, interval: float) -> bool:
            pace_calls.append((stop, interval))
            self.assertEqual(statuses, ["unready:server_a"])
            self.assertEqual(
                [_logged_event(record) for record in logs.records],
                [("INFO", {"provider_event": "server_a_unavailable"})],
            )
            return False

        with patch(
            "magnet_provider.controller.run_one",
            new=AsyncMock(return_value=InputReadUnavailable()),
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=lambda _path, status: statuses.append(status),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=status_board,
                forced_shutdown=asyncio.Event(),
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition
            .CONTINUE_CURRENT_TRAVERSAL_WITH_FEED_RECOVERY_PENDING,
        )
        self.assertEqual(pace_calls, [(status_board.stop_event, 5)])

    async def test_uncertain_start_uses_delay_only_pacing_before_conflict_hold(
        self,
    ) -> None:
        lane = _running_lane_for_processor()
        selection, client = _start_replay_scenario(
            lane,
            (
                _start_failure(503, may_have_committed=True),
                _start_failure(409, problem_code="provider_attempt_key_conflict"),
            ),
        )
        pace = AsyncMock(return_value=False)
        hold = AsyncMock(return_value=1)

        with patch(
            "magnet_provider.controller._lane_hold.hold_analysis_lane",
            hold,
        ):
            result = await _controller.run_selected_job(
                selection,
                lane=lane,
                observation_api=client, progress_api=client, intake_api=client,
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(result, _controller.SelectedJobDisposition.EXIT_FAILURE)
        self.assertIs(client.start_commands[0], client.start_commands[1])
        pace.assert_awaited_once_with(None, 5)
        self.assertIs(type(hold.await_args.args[1]), StartConflict)

    async def test_start_pacing_failure_crosses_after_controller_release(
        self,
    ) -> None:
        lane = _running_lane_for_processor()
        selection, client = _start_replay_scenario(
            lane,
            (
                _start_failure(503, may_have_committed=True),
            ),
        )
        failure = RuntimeError("start pacing failed")
        report_hold = Mock()
        ownership = ProviderAttemptOwnership()
        provider_attempt_key = _controller._provider_attempt_key_for(
            selection,
            lane.authority,
        )

        with patch(
            "magnet_provider.controller._lane_hold.report_analysis_lane_hold",
            report_hold,
        ):
            with self.assertRaises(RuntimeError) as raised:
                await _controller.run_selected_job(
                    selection,
                    lane=lane,
                    observation_api=client, progress_api=client, intake_api=client,
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(side_effect=failure),
                    attempt_ownership=ownership,
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        self.assertIs(raised.exception, failure)
        report_hold.assert_not_called()
        traceback = raised.exception.__traceback__
        while traceback is not None:
            self.assertNotIn(
                traceback.tb_frame.f_code.co_name,
                {"run_one", "_run_one_lifecycle"},
            )
            traceback = traceback.tb_next
        self.assertTrue(ownership.claim(provider_attempt_key))
        ownership.release(provider_attempt_key)

    async def test_graceful_stop_does_not_abort_terminal_redelivery(self) -> None:
        stop_event = asyncio.Event()
        pace = AsyncMock(return_value=False)

        async def run_one_during_stop(
            _selection: DiscoveredJob,
            **arguments: object,
        ) -> CompleteDeliveryUncertainty:
            wait = arguments["wait_before_terminal_redelivery"]
            if not callable(wait):
                raise AssertionError("redelivery wait is not callable")
            stop_event.set()
            self.assertTrue(await wait())
            return CompleteDeliveryUncertainty(
                reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key="attempt",
                execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                terminal_command_sha256="sha256:" + "1" * 64,
            )

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=run_one_during_stop,
        ), patch("magnet_provider.provider_status._replace_status"):
            result = await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=_ready_status_board(stop_event=stop_event),
                forced_shutdown=asyncio.Event(),
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertIs(
            result,
            _controller.SelectedJobDisposition.CONTINUE_CURRENT_TRAVERSAL,
        )
        pace.assert_awaited_once_with(None, 5)

    async def test_redelivery_status_failure_does_not_report_a_false_hold(
        self,
    ) -> None:
        controller_released = False

        async def run_one_after_failed_status(
            _selection: DiscoveredJob,
            **arguments: object,
        ) -> CompleteDeliveryUncertainty:
            nonlocal controller_released
            wait = arguments["wait_before_terminal_redelivery"]
            if not callable(wait):
                raise AssertionError("redelivery wait is not callable")
            self.assertFalse(await wait())
            controller_released = True
            return CompleteDeliveryUncertainty(
                reason=TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key="attempt",
                execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                terminal_command_sha256="sha256:" + "1" * 64,
            )

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=run_one_after_failed_status,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=StatusPublishError(),
        ), self.assertNoLogs("magnet_provider", logging.INFO):
            with self.assertRaises(StatusPublishError):
                await _controller.run_selected_job(
                    _selection("job:first"),
                    lane=_running_lane_for_processor(),
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(),
                    attempt_ownership=ProviderAttemptOwnership(),
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        self.assertTrue(controller_released)

    async def test_forced_shutdown_does_not_discard_redelivery_failure(
        self,
    ) -> None:
        failure = StatusPublishError()
        forced_shutdown = asyncio.Event()
        forced_shutdown.set()
        report_hold = Mock()

        async def fail_after_redelivery_status(
            _selection: DiscoveredJob,
            **arguments: object,
        ) -> None:
            wait = arguments["wait_before_terminal_redelivery"]
            if not callable(wait):
                raise AssertionError("redelivery wait is not callable")
            self.assertFalse(await wait())
            raise FatalRunError(
                "terminal_delivery_exception",
                evidence=CompleteDeliveryUncertainty(
                    reason=(
                        TerminalDeliveryEvidenceReason.DELIVERY_COMMIT_POSSIBLE
                    ),
                    provider_attempt_key="attempt",
                    execution_attempt_ref=(
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    terminal_command_sha256="sha256:" + "1" * 64,
                ),
            )

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=fail_after_redelivery_status,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=failure,
        ), patch(
            "magnet_provider.controller._lane_hold.report_analysis_lane_hold",
            report_hold,
        ):
            with self.assertRaises(StatusPublishError) as raised:
                await _controller.run_selected_job(
                    _selection("job:first"),
                    lane=_running_lane_for_processor(),
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=forced_shutdown,
                    pace=AsyncMock(),
                    attempt_ownership=ProviderAttemptOwnership(),
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        self.assertIs(raised.exception, failure)
        report_hold.assert_not_called()

    async def test_terminal_cutoff_does_not_discard_control_failure(self) -> None:
        failure = StatusPublishError()

        async def cutoff_after_control_failure(
            _selection: DiscoveredJob,
            **arguments: object,
        ) -> None:
            report = arguments["report_analysis_availability"]
            wait = arguments["wait_before_terminal_redelivery"]
            self.assertFalse(await report(False))
            await wait()
            self.fail("terminal redelivery did not observe forced cutoff")

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=cutoff_after_control_failure,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=(failure, None),
        ):
            with self.assertRaises(StatusPublishError) as raised:
                await _controller.run_selected_job(
                    _selection("job:first"),
                    lane=_running_lane_for_processor(),
                    observation_api=object(), progress_api=object(), intake_api=object(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(return_value=True),
                    attempt_ownership=ProviderAttemptOwnership(),
                    terminal_handoff=SimpleNamespace(admission_paused=False),
                )

        self.assertIs(raised.exception, failure)
        self.assertIsNone(raised.exception.__context__)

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
                        "error.reason": (
                            "provider_feed_read_failed"
                        ),
                    },
                )
            ],
        )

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

    async def test_selected_job_outage_precedes_failed_status_projection(
        self,
    ) -> None:
        effects: list[object] = []
        loaded = ProviderEventLogging.load()
        event_logging = ProviderEventLogging(
            _destinations={
                **loaded._destinations,
                _events.ServerAUnavailable: effects.append,
            }
        )
        status_board = _ready_status_board()
        pace = AsyncMock()

        def fail_status(_path: Path, status: str) -> None:
            effects.append(("status", status))
            raise StatusPublishError()

        with patch.object(
            ProviderEventLogging,
            "load",
            return_value=event_logging,
        ), patch(
            "magnet_provider.controller.run_one",
            AsyncMock(return_value=InputReadUnavailable()),
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=fail_status,
        ), self.assertRaises(StatusPublishError):
            await _controller.run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                observation_api=object(), progress_api=object(), intake_api=object(),
                status_board=status_board,
                forced_shutdown=asyncio.Event(),
                pace=pace,
                attempt_ownership=ProviderAttemptOwnership(),
                terminal_handoff=SimpleNamespace(admission_paused=False),
            )

        self.assertEqual(
            effects,
            [
                "provider_event='server_a_unavailable'",
                ("status", "unready:server_a"),
            ],
        )
        pace.assert_not_awaited()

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
            [("INFO", {"provider_event": "unexpected_internal_exception", "detail": ANY})],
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
        processor.process = AsyncMock()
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
                lane=_running_lane_for_processor(processor), observation_api=client, progress_api=client, intake_api=intake,
                status_board=_ready_status_board(), forced_shutdown=asyncio.Event(), pace=AsyncMock(),
                attempt_ownership=ProviderAttemptOwnership(), terminal_handoff=SimpleNamespace(admission_paused=False),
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
        processor.process.assert_not_awaited()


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
    async def test_processor_unavailability_does_not_block_another_lane(
        self,
    ) -> None:
        product = _multi_implementation_product()
        first, second = (item for item in product.implementations)
        stop = asyncio.Event()
        forced_shutdown = asyncio.Event()
        processor_waiting = asyncio.Event()

        unavailable = _TrackingProcessor(
            first.identity.analysis_kind_ref, ready=False
        )
        available = _TrackingProcessor(
            second.identity.analysis_kind_ref, ready=True
        )

        selection = _selection_for_implementation(second, "job:second")
        second_feed = _completion_feed(selection)

        async def pace(
            interrupt: asyncio.Event | None, _interval: float
        ) -> bool:
            self.assertIs(interrupt, stop)
            processor_waiting.set()
            await stop.wait()
            return True

        async def complete_selected_job(
            selected: DiscoveredJob, **arguments: object
        ) -> TerminalHandoffAccepted:
            self.assertIs(selected, selection)
            self.assertEqual(arguments["implementation_ref"], second.identity.implementation_ref)
            self.assertIs(arguments["analysis_processor"], available)
            await processor_waiting.wait()
            return _handoff_accepted()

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
                    first, unavailable, object(), status_board, forced_shutdown
                ),
                _lane_admission_operation(
                    second,
                    available,
                    second_feed,
                    status_board,
                    forced_shutdown,
                ),
            )
            with patch(
                "magnet_provider.controller.run_one",
                side_effect=complete_selected_job,
            ) as run_one_call:
                result = await _run_collection_until(
                    pace,
                    operations,
                    stop,
                    processor_waiting,
                    available.second_readiness,
                )

        self.assertEqual(result, 0)
        run_one_call.assert_awaited_once()
        self.assertGreaterEqual(unavailable.readiness_checks, 1)
        self.assertGreaterEqual(available.readiness_checks, 2)

    async def test_analysis_retry_does_not_block_another_lane(self) -> None:
        product = _multi_implementation_product()
        first, second = (item for item in product.implementations)
        stop = asyncio.Event()
        forced_shutdown = asyncio.Event()
        analysis_waiting = asyncio.Event()

        first_processor = _TrackingProcessor(
            first.identity.analysis_kind_ref, ready=True
        )
        second_processor = _TrackingProcessor(
            second.identity.analysis_kind_ref, ready=True
        )
        first_selection = _selection_for_implementation(first, "job:first")
        second_selection = _selection_for_implementation(second, "job:second")

        async def pace(
            interrupt: asyncio.Event | None, _interval: float
        ) -> bool:
            if interrupt is None:
                analysis_waiting.set()
            else:
                self.assertIs(interrupt, stop)
            await stop.wait()
            return True

        async def run_selected_job(
            selected: DiscoveredJob, **arguments: object
        ) -> object:
            if arguments["implementation_ref"] == first.identity.implementation_ref:
                self.assertIs(selected, first_selection)
                self.assertIs(arguments["analysis_processor"], first_processor)
                report = arguments["report_analysis_availability"]
                wait = arguments["wait_before_analysis_retry"]
                self.assertTrue(callable(report) and callable(wait))
                await report(False)
                self.assertFalse(await wait())
                return _job_cancelled()
            self.assertEqual(arguments["implementation_ref"], second.identity.implementation_ref)
            self.assertIs(selected, second_selection)
            self.assertIs(arguments["analysis_processor"], second_processor)
            await analysis_waiting.wait()
            return _handoff_accepted()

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
                    _completion_feed(first_selection),
                    status_board,
                    forced_shutdown,
                ),
                _lane_admission_operation(
                    second,
                    second_processor,
                    _completion_feed(second_selection),
                    status_board,
                    forced_shutdown,
                ),
            )
            with patch(
                "magnet_provider.controller.run_one",
                side_effect=run_selected_job,
            ) as run_one_call:
                result = await _run_collection_until(
                    pace,
                    operations,
                    stop,
                    analysis_waiting,
                    second_processor.second_readiness,
                )

        self.assertEqual(result, 0)
        self.assertEqual(run_one_call.await_count, 2)
        self.assertGreaterEqual(second_processor.readiness_checks, 2)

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

    async def test_reconciliation_hold_does_not_block_another_lane(self) -> None:
        product = _multi_implementation_product()
        first, second = (item for item in product.implementations)
        stop = asyncio.Event()
        forced_shutdown = asyncio.Event()
        hold_published = asyncio.Event()
        second_polled = asyncio.Event()

        first_processor = _TrackingProcessor(
            first.identity.analysis_kind_ref, ready=True
        )
        second_processor = _TrackingProcessor(
            second.identity.analysis_kind_ref, ready=True
        )
        first_selection = _selection_for_implementation(first, "job:first")
        second_feed = _FeedClient(())

        async def reconcile(
            selected: DiscoveredJob, **arguments: object
        ) -> AttemptStateContradiction:
            self.assertIs(selected, first_selection)
            self.assertEqual(arguments["implementation_ref"], first.identity.implementation_ref)
            self.assertIs(arguments["analysis_processor"], first_processor)
            return AttemptStateContradiction(
                provider_attempt_key="magnet-provider.v1:" + "a" * 64,
                execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            )

        async def poll_after_hold(**arguments: object) -> JobPage:
            await hold_published.wait()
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

        second_feed.jobs = AsyncMock(side_effect=poll_after_hold)
        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "status"
            status_board = ProviderStatusBoard(
                status_path,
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
                    _completion_feed(first_selection),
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

            def publish(path: Path, status: str) -> None:
                _replace_status(path, status)
                if status == "held:reconciliation":
                    hold_published.set()

            pace = AsyncMock(side_effect=AssertionError("pace was not expected"))
            with patch(
                "magnet_provider.controller.run_one",
                side_effect=reconcile,
            ) as run_one_call, patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ):
                result = await _run_collection_until(
                    pace,
                    operations,
                    stop,
                    hold_published,
                    second_polled,
                )
            self.assertEqual(status_path.read_bytes(), b"held:reconciliation\n")

        self.assertEqual(result, 1)
        run_one_call.assert_awaited_once()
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
    async def process(
        self,
        _request: AnalysisRequest,
        /,
        *,
        progress: AttemptProgressReporter,
    ) -> AnalysisOutcome:
        del progress
        raise AssertionError("processor execution was not expected")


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
            lane=lane,
            observation_api=provider_client, progress_api=provider_client, intake_api=provider_client,
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            pace=pace,
            attempt_ownership=ProviderAttemptOwnership(),
            terminal_handoff=SimpleNamespace(admission_paused=False),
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
    return {
        name: ast.literal_eval(value)
        for field in message.split("; ")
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


def _start_replay_scenario(
    lane: RunningAnalysisLane,
    start_outcomes: tuple[object, ...],
) -> tuple[DiscoveredJob, "_StartReplayClient"]:
    canonical_input = b"fixture input"
    selection = DiscoveredJob(
        input=FeedInputFacts(
            job_ref="job:start-replay",
            input_schema_id="nmr.job.specification.text.v1",
            input_fingerprint="sha256:" + sha256(canonical_input).hexdigest(),
            input_byte_length=len(canonical_input),
        ),
        analysis_kind_ref=lane.identity.analysis_kind_ref,
        created_at=datetime(2026, 7, 17, 1, tzinfo=UTC),
    )
    return (
        selection,
        _StartReplayClient(
            selection,
            canonical_input,
            start_outcomes=start_outcomes,
        ),
    )


def _selection_for_implementation(
    implementation: AnalysisImplementation,
    job_ref: str,
) -> DiscoveredJob:
    return replace(
        _selection(job_ref),
        analysis_kind_ref=implementation.identity.analysis_kind_ref,
    )


def _handoff_accepted(operation="complete") -> TerminalHandoffAccepted:
    return TerminalHandoffAccepted(
        provider_attempt_key="magnet-provider.v1:" + "2" * 64,
        execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
        terminal_command_sha256="sha256:" + "1" * 64,
        operation=operation,
    )


def _job_cancelled() -> JobCancelled:
    return JobCancelled(
        provider_attempt_key="magnet-provider.v1:" + "2" * 64,
        execution_attempt_ref="execution_attempt:sha256:" + "3" * 64,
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


class _CompleteLaneProviderClient:



    async def read_execution_attempt(
        self, *_args: object, **_kwargs: object
    ) -> object:
        raise AssertionError("provider client port was not expected")

    async def report_attempt_progress(
        self, *_args: object, **_kwargs: object
    ) -> object:
        raise AssertionError("provider client port was not expected")




class _StartReplayClient(_CompleteLaneProviderClient):
    def __init__(
        self,
        selection: DiscoveredJob,
        canonical_input: bytes,
        *,
        start_outcomes: tuple[object, ...],
    ) -> None:
        self._selection = selection
        self._canonical_input = canonical_input
        self._start_outcomes = iter(start_outcomes)
        self.start_commands: list[object] = []

    async def job_input(self, feed, *, analysis_kind_ref, owner):
        if owner is not self or feed is not self._selection.input or analysis_kind_ref != self._selection.analysis_kind_ref:
            raise AssertionError("Unexpected input owner or identity")
        return VerifiedJobInput(feed, self._canonical_input)

    async def start_attempt(self, body, *, job_ref, analysis_kind_ref, provider_ref, owner):
        if owner is not self or job_ref != self._selection.input.job_ref or analysis_kind_ref != self._selection.analysis_kind_ref:
            raise AssertionError("START changed its intake owner or Job identity")
        self.start_commands.append(body)
        result = next(self._start_outcomes)
        if type(result) is ApiFailure:
            self.last_failure = result
            self.retired = False
            raise result
        return result

    async def retire(self, *, owner):
        if owner is not self:
            raise AssertionError("START retirement changed its owner")
        self.retired = True

    def can_replay_start(self, failure):
        if failure is not self.last_failure or not self.retired:
            raise AssertionError("START permission was consulted before retirement")
        return True


def _start_failure(status, *, problem_code=None, may_have_committed=False):
    failure = ApiFailure("start Execution Attempt", "Scripted refusal", response=HttpResponse(status, (), b""))
    failure.problem_code = problem_code
    failure.attempt_mutation_may_have_committed = may_have_committed
    return failure


def _lane_executor_arguments(
    *,
    stop_event: asyncio.Event | None = None,
    resources: AnalysisLaneService | None = None,
) -> dict[str, object]:
    stop = stop_event or asyncio.Event()
    if resources is None:
        resources = _lane_executor_resources()
    return {
        "resources": resources,
        "credential": _signing_credential(),
        "observation_api": object(),
        "progress_api": object(),
        "intake_api": _FeedClient(()),
        "status_board": _status_board(Path("/unused"), stop),
        "pace": AsyncMock(),
        "forced_shutdown": asyncio.Event(),
        "attempt_ownership": ProviderAttemptOwnership(),
        "terminal_handoff": SimpleNamespace(admission_paused=False),
    }


async def _run_lane_service(**arguments: object) -> int:
    service = arguments.pop("resources")
    if not isinstance(service, AnalysisLaneService):
        raise AssertionError("lane service must retain its exact owner")
    return await service.run(**arguments)


def _lane_executor_resources() -> AnalysisLaneService:
    return AnalysisLaneService(
        _lane_spec(E01_IMPLEMENTATION, _lane_policy(), Mock())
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
    provider: _FeedClient,
    stop: asyncio.Event,
    status: Path,
    pace: object,
    *,
    analysis_processor: object | None = None,
    policy: AnalysisLanePolicy | None = None,
) -> dict[str, object]:
    return {
        "lane": _running_lane_for_processor(analysis_processor, policy),
        "observation_api": object(),
        "progress_api": object(),
        "intake_api": provider,
        "status_board": _status_board(status, stop),
        "forced_shutdown": asyncio.Event(),
        "pace": pace,
        "attempt_ownership": ProviderAttemptOwnership(),
        "terminal_handoff": SimpleNamespace(admission_paused=False),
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
        maximum_cancellation_observation_gap_seconds=45,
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
schema_id = "magnet.provider.process.config.v1-6"
product_id = "lane_service_fixture"

[signing_identity]
profile = "run"
provider_ref = "provider:nmr-core"
credential_ref = "credential:run-nmr-core-ed25519"

[server_a]
origin = "https://api.example.test"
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
maximum_gap_seconds = 45

[implementations.e01.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""
