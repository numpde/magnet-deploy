"""Prove one analysis lane's activation, admission, recovery, and hold lifecycle."""


from __future__ import annotations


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

import magnet_provider.provider_events as _events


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
    AttemptCompleteReceipt,
    AttemptFailReceipt,
    prepare_attempt_fail,
)


from magnet_provider.attempt_start import (
    AttemptStartReceipt,
    StartDisposition,
)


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
    _recover_terminal_intent,
    _retains_exact_replayable_terminal_reconciliation,
    _run_selected_job,
    require_analysis_lane_provider_client,
    validate_analysis_lane_startup,
)


from magnet_provider.run_outcome import (
    AnalysisProcessorUnavailable,
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    ExistingInProgress,
    ExistingTerminal,
    FailReconciliationNeeded,
    FatalRunError,
    InputReadUnavailable,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InvalidStartResponseEvidence,
    JobCancelled,
    SelectionNotAdmitted,
    StartConflict,
    StartReconciliationNeeded,
    StaleSelection,
    TerminalReconciliationReason,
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


from magnet_provider.job_feed import (
    JobFeedPage,
    JobFeedUnavailable,
    SelectedJob,
)
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptUnavailable,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)


from magnet_provider.job_input import AdmittedFeedInputFacts


from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
)


from magnet_provider.provider_event_logging import ProviderEventLogging


from magnet_provider.provider_hello import (
    PreparedProviderHello,
    ProviderHelloUnavailable,
)


from magnet_provider.provider_policy import AnalysisLanePolicy, ProviderSharedPolicy


from magnet_provider.provider_product import (
    ConfiguredProvider,
    DecodedProviderPolicy,
    ProviderProduct,
)


from magnet_provider.provider_status import (
    ProviderStatusBoard,
    StatusPublishError,
    _replace_status,
)


from magnet_provider_products.default import PRODUCT


from magnet_provider.startup_documents import (
    ProviderSigningCredential,
    _CREDENTIAL_SCHEMA_ID,
)


from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


from magnet_provider.terminal_intent import (
    TerminalIntent,
    TerminalIntentError,
    TerminalIntentUnavailable,
)


_FIXTURE_IDENTITY = AnalysisImplementationIdentity(
    "fixture",
    "fixture_analysis",
)


_TestPace = Callable[[asyncio.Event | None, float], Awaitable[bool]]


_TestLaneOperation = Callable[[_TestPace], Awaitable[int]]


class _LaneOperationExitedEarly(AssertionError):
    """A fixture lane returned before the test's stop authority was set."""


_ADMISSION_IDENTITY = E01_IMPLEMENTATION.identity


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

    def test_unreadable_failure_policy_has_implementation_evidence(self) -> None:
        implementation = _fixture_implementation()

        with patch(
            "magnet_provider.analysis_lane_service.read_bounded_regular_file",
            side_effect=LocalInputSnapshotError(LocalInputFailureReason.UNREADABLE),
        ), self.assertRaises(
            AnalysisImplementationPreparationStartupError
        ) as raised:
            _load_failure_policy(implementation)

        self.assertIs(raised.exception.identity, implementation.identity)
        self.assertEqual(raised.exception.preparation_stage, "failure_policy")
        self.assertEqual(raised.exception.detail, "input_unavailable")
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

        self.assertEqual(authority.generation.provider_ref, credential.provider_ref)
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
    def test_provider_client_validator_composes_the_owned_validators(self) -> None:
        client = _CompleteLaneProviderClient()

        with patch(
            "magnet_provider.analysis_lane_service._provider_protocol."
            "require_provider_protocol_client",
            return_value=client,
        ) as require_protocol, patch(
            "magnet_provider.analysis_lane_service._job_feed."
            "require_provider_job_feed_client",
            return_value=client,
        ) as require_feed:
            self.assertIs(require_analysis_lane_provider_client(client), client)

        require_protocol.assert_called_once_with(client)
        require_feed.assert_called_once_with(client)

    def test_service_retains_the_exact_validated_runtime_store(self) -> None:
        supplied = object()
        validated = _NoTerminalIntents()

        with patch(
            "magnet_provider.analysis_lane_service."
            "require_terminal_intent_runtime_store",
            return_value=validated,
        ) as require_store:
            service = AnalysisLaneService(_v1_2_spec(), supplied)

        require_store.assert_called_once_with(supplied)
        self.assertIs(service.terminal_intents, validated)

    async def test_invalid_provider_ports_precede_store_or_runtime_work(self) -> None:
        invalid_feed_client = _CompleteLaneProviderClient()
        invalid_feed_client.read_job_feed_page = object()
        for provider_client in (object(), invalid_feed_client):
            with self.subTest(provider_client=provider_client):
                events: list[str] = []
                service = AnalysisLaneService(
                    _v1_2_spec(), _NoTerminalIntents(events)
                )

                with patch.object(
                    AnalysisLaneService, "activate"
                ) as activate, self.assertRaises(TypeError):
                    await service.run(
                        AsyncMock(),
                        credential=_signing_credential(),
                        provider_client=provider_client,
                        status_board=object(),
                        forced_shutdown=asyncio.Event(),
                    )

                self.assertEqual(events, [])
                activate.assert_not_called()

    async def test_invalid_status_board_precedes_store_or_runtime_work(self) -> None:
        events: list[str] = []
        service = AnalysisLaneService(_v1_2_spec(), _NoTerminalIntents(events))

        with patch.object(
            AnalysisLaneService, "activate"
        ) as activate, self.assertRaises(TypeError):
            await service.run(
                AsyncMock(),
                credential=_signing_credential(),
                provider_client=_CompleteLaneProviderClient(),
                status_board=object(),
                forced_shutdown=asyncio.Event(),
            )

        self.assertEqual(events, [])
        activate.assert_not_called()

    async def test_unactivated_cleanup_is_a_noop_and_store_close_delegates(self) -> None:
        store = Mock()
        service = AnalysisLaneService(_v1_2_spec(), store)

        await service.interrupt()
        await service.aclose()
        service.close_terminal_intents()

        store.close.assert_called_once_with()

    def test_invalid_owner_is_rejected_before_activation(self) -> None:
        configured = _v1_2_spec()
        activate_owner = Mock()
        prepared = PreparedRuntimeActivation(
            construct_owner=Mock(return_value=object()),
            activate_owner=activate_owner,
        )
        service = AnalysisLaneService(configured, _NoTerminalIntents())

        with patch(
            "magnet_provider.analysis_lane_service._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ), self.assertRaises(InvalidAnalysisRuntimeStartupError) as raised:
            service.activate(_signing_credential())

        self.assertEqual(raised.exception.detail, "invalid_runtime_owner")
        activate_owner.assert_not_called()

    async def test_invalid_activated_processor_retains_owner_for_cleanup(self) -> None:
        configured = _v1_2_spec()
        owner = _CloseOwner()
        prepared = PreparedRuntimeActivation(
            construct_owner=Mock(return_value=owner),
            activate_owner=Mock(return_value=object()),
        )
        service = AnalysisLaneService(configured, _NoTerminalIntents())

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
            lambda: AnalysisLaneService(configured, _NoTerminalIntents()).activate(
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
        configured = _v1_2_spec()
        failure = RuntimeError("private constructor failure")
        construct_owner = Mock(side_effect=failure)
        prepared = PreparedRuntimeActivation(
            construct_owner=construct_owner,
            activate_owner=Mock(),
        )
        service = AnalysisLaneService(configured, _NoTerminalIntents())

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
    async def test_analysis_unavailability_backs_off_inside_one_operation(
        self,
    ) -> None:
        delays: list[float] = []
        statuses: list[str] = []
        lane = _running_lane_for_processor()
        provider, store = object(), _NoTerminalIntents()

        async def pace(_stop: asyncio.Event | None, interval: float) -> bool:
            delays.append(interval)
            return False

        async def recovering_run(*_args: object, **kwargs: object) -> object:
            report_analysis = kwargs["report_analysis_availability"]
            wait_for_retry = kwargs["wait_before_analysis_retry"]
            report_observation = kwargs[
                "report_attempt_observation_availability"
            ]
            await report_analysis(False)
            for _ in range(6):
                await wait_for_retry()
            await report_observation(False)
            await report_analysis(True)
            await report_observation(True)
            return AttemptCompleteReceipt(
                execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                analysis_result_ref="analysis_result:sha256:" + "1" * 64,
                committed_at=datetime(2026, 7, 21, tzinfo=UTC),
                replayed=False,
            )

        with (
            patch(
                "magnet_provider.controller.run_one",
                side_effect=recovering_run,
            ) as run,
            patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=lambda _path, value: statuses.append(value),
            ),
            self.assertLogs("magnet_provider", logging.INFO) as logs,
        ):
            outcome = await _run_selected_job(
                _selection("job:first"),
                lane=lane,
                provider_client=provider,
                terminal_intents=store,
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )

        self.assertIsNone(outcome)
        self.assertEqual(run.await_count, 1)
        arguments = run.call_args.kwargs
        self.assertEqual(
            arguments["implementation_ref"], lane.identity.implementation_ref
        )
        self.assertIs(arguments["authority"], lane.authority)
        self.assertIs(arguments["analysis_processor"], lane.processor)
        self.assertIs(arguments["provider_client"], provider)
        self.assertIs(arguments["terminal_intents"], store)
        self.assertEqual(delays, [5, 10, 20, 40, 60, 60])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "analysis_unavailable",
                        "self.identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "self.identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                    },
                ),
                (
                    "INFO",
                    {"provider_event": "attempt_observation_unavailable"},
                ),
                (
                    "INFO",
                    {
                        "provider_event": "analysis_recovered",
                        "self._analysis_retry_count": 6,
                        "self.identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "self.identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                    },
                ),
                (
                    "INFO",
                    {"provider_event": "attempt_observation_recovered"},
                ),
            ],
        )
        self.assertEqual(
            statuses,
            [
                "unready:analysis",
                "unready:server_a",
                "ready",
                "unready:processor",
                "ready",
            ],
        )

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
            return AttemptCompleteReceipt(
                execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                analysis_result_ref="analysis_result:sha256:" + "1" * 64,
                committed_at=datetime(2026, 7, 21, tzinfo=UTC),
                replayed=False,
            )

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
                await _run_selected_job(
                    _selection("job:first"),
                lane=_running_lane_for_processor(),
                    provider_client=object(),
                    terminal_intents=_NoTerminalIntents(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=pace,
                )

        self.assertTrue(terminal_outcome_reached)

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
            outcome = await _run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )

        self.assertIsNone(outcome)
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
                            JobFeedPage(
                                has_provider_execution_attempt=True,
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
        page = JobFeedPage(
            has_provider_execution_attempt=True,
            jobs=(_selection("job:first"),),
            next_cursor=None,
        )
        arguments = _admission_arguments(
            _FeedClient((page,)), asyncio.Event(), Path("/unused"), AsyncMock()
        )
        lane = arguments["lane"]
        selected = AsyncMock(return_value=0)

        with patch(
            "magnet_provider.analysis_lane_service._run_selected_job", selected
        ), patch("magnet_provider.provider_status._replace_status"):
            result = await _admit_serially(**arguments)

        self.assertEqual(result, 0)
        self.assertIs(selected.call_args.kwargs["lane"], lane)

    async def test_retains_one_traversal_across_terminal_candidates(self) -> None:
        first, second = _selection("job:first"), _selection("job:second")
        provider = _FeedClient(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(first, second),
                    next_cursor=None,
                ),
                JobFeedPage(
                    has_provider_execution_attempt=False,
                    jobs=(),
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
        self.assertEqual(provider.views, [True, False])
        self.assertEqual(scripted_run.await_count, 2)
        self.assertEqual(pace_calls, [5.0])

    async def test_processor_unavailability_waits_for_recovery_before_retry(
        self,
    ) -> None:
        selection = _selection("job:first")
        provider = _FeedClient(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(selection,),
                    next_cursor=None,
                ),
                JobFeedPage(
                    has_provider_execution_attempt=False,
                    jobs=(),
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
            exit_code = await _run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(StopDuringReadiness()),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(stop_event=stop),
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(statuses, ["unready:processor"])

    async def test_terminal_recheck_preserves_server_outage_until_feed_recovers(
        self,
    ) -> None:
        first, second = _selection("job:first"), _selection("job:second")
        provider = _FeedClient(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(first, second),
                    next_cursor=None,
                ),
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(),
                    next_cursor=None,
                ),
                JobFeedPage(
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
                AttemptFailReceipt(
                    execution_attempt_ref=(
                        "execution_attempt:sha256:" + "2" * 64
                    ),
                    committed_at=datetime(2026, 7, 19, tzinfo=UTC),
                    replayed=False,
                ),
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
        self.assertEqual(provider.views, [True, True, False])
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
                JobFeedUnavailable(),
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(),
                    next_cursor=None,
                ),
                JobFeedPage(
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
                    [("INFO", {"provider_event": "job_feed_unavailable"})],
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
        self.assertEqual(provider.views, [True, True, False])
        self.assertEqual(statuses, ["unready:server_a", "ready"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "job_feed_unavailable"})],
        )

    async def test_page_budget_holds_capacity_without_restarting(self) -> None:
        selection = _selection("job:first")
        provider = _FeedClient(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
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
                        "has_provider_execution_attempt": True,
                    },
                )
            ],
        )

    async def test_hold_evidence_survives_status_publication_failure(self) -> None:
        selection = _selection("job:first")
        provider = _FeedClient(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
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
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "feed_capacity_reached",
                        "has_provider_execution_attempt": True,
                    },
                ),
                ("INFO", {"provider_event": "status_publish_failed"}),
            ],
        )

    async def test_closed_hold_outcomes_publish_once_and_stop_admission(self) -> None:
        cases = (
            (
                ExistingInProgress(
                    AttemptStartReceipt(
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        started_at=datetime(2026, 7, 29, tzinfo=UTC),
                        disposition=StartDisposition.REPLAYED_IN_PROGRESS,
                    )
                ),
                "held:attempt_in_progress",
                {
                    "provider_event": "attempt_in_progress",
                    "receipt.provider_attempt_key": "attempt",
                    "receipt.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "started_at": "2026-07-29T00:00:00Z",
                },
            ),
            (
                StartConflict("attempt"),
                "held:attempt_conflict",
                {
                    "provider_event": "attempt_conflict",
                    "provider_attempt_key": "attempt",
                },
            ),
            (
                StartReconciliationNeeded(
                    "attempt",
                    protocol_failure_reason=(
                        ProviderProtocolFailureReason.AUTHENTICATION_FAILED
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "start",
                    "reconciliation_evidence": "required",
                    "protocol_failure_reason.value": "authentication_failed",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=AnalysisReconciliationNeeded(
                        reason=AnalysisReconciliationReason.INDETERMINATE,
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "analysis",
                    "reconciliation_evidence": "required",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "reconciliation_reason": "analysis_indeterminate",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=InvalidStartResponseEvidence(
                        reason="invalid_response_json",
                        provider_attempt_key="attempt",
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "start",
                    "reconciliation_evidence": "invalid_response",
                    "reconciliation_reason": "invalid_response_json",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=DriftingStartResponseEvidence(
                        reason="job_ref_mismatch",
                        provider_attempt_key="attempt",
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "start",
                    "reconciliation_evidence": "drifting_response",
                    "reconciliation_reason": "job_ref_mismatch",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=InvalidCompleteResponseEvidence(
                        reason="invalid_response_json",
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        terminal_command_sha256="sha256:" + "1" * 64,
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "complete",
                    "reconciliation_evidence": "invalid_response",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "outcome.terminal_command_sha256": "sha256:" + "1" * 64,
                    "reconciliation_reason": "invalid_response_json",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=DriftingCompleteResponseEvidence(
                        reason="result_fingerprint_mismatch",
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        terminal_command_sha256="sha256:" + "1" * 64,
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "complete",
                    "reconciliation_evidence": "drifting_response",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "outcome.terminal_command_sha256": "sha256:" + "1" * 64,
                    "reconciliation_reason": "result_fingerprint_mismatch",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=InvalidFailResponseEvidence(
                        reason="invalid_response_json",
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        terminal_command_sha256="sha256:" + "1" * 64,
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "fail",
                    "reconciliation_evidence": "invalid_response",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "outcome.terminal_command_sha256": "sha256:" + "1" * 64,
                    "reconciliation_reason": "invalid_response_json",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=DriftingFailResponseEvidence(
                        reason="failure_message_mismatch",
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        terminal_command_sha256="sha256:" + "1" * 64,
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "fail",
                    "reconciliation_evidence": "drifting_response",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "outcome.terminal_command_sha256": "sha256:" + "1" * 64,
                    "reconciliation_reason": "failure_message_mismatch",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=CompleteReconciliationNeeded(
                        reason=(
                            TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED
                        ),
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        terminal_command_sha256="sha256:" + "1" * 64,
                        protocol_failure_reason=(
                            ProviderProtocolFailureReason.AUTHENTICATION_FAILED
                        ),
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "complete",
                    "reconciliation_evidence": "required",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "outcome.terminal_command_sha256": "sha256:" + "1" * 64,
                    "reconciliation_reason": "delivery_proven_not_committed",
                    "protocol_failure_reason.value": "authentication_failed",
                },
            ),
            (
                FatalRunError(
                    "input_bearing_detail",
                    reconciliation=FailReconciliationNeeded(
                        reason=(
                            TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE
                        ),
                        provider_attempt_key="attempt",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        terminal_command_sha256="sha256:" + "1" * 64,
                    ),
                ),
                "held:reconciliation",
                {
                    "provider_event": "reconciliation_required",
                    "outcome.provider_attempt_key": "attempt",
                    "reconciliation_stage": "fail",
                    "reconciliation_evidence": "required",
                    "outcome.execution_attempt_ref": (
                        "execution_attempt:sha256:" + "0" * 64
                    ),
                    "outcome.terminal_command_sha256": "sha256:" + "1" * 64,
                    "reconciliation_reason": "delivery_commit_possible",
                },
            ),
        )
        for scripted_outcome, expected_status, expected_facts in cases:
            with self.subTest(status=expected_status):
                stop = asyncio.Event()
                statuses: list[str] = []

                def publish(_path: Path, value: str) -> None:
                    statuses.append(value)
                    stop.set()

                run_one = (
                    AsyncMock(side_effect=scripted_outcome)
                    if isinstance(scripted_outcome, BaseException)
                    else AsyncMock(return_value=scripted_outcome)
                )
                with (
                    self.assertLogs(
                        "magnet_provider",
                        level="INFO",
                    ) as logs,
                    patch(
                        "magnet_provider.controller.run_one",
                        run_one,
                    ),
                    patch(
                        "magnet_provider.provider_status._replace_status",
                        side_effect=publish,
                    ),
                ):
                    result = await _run_selected_job(
                        _selection("job:first"),
                lane=_running_lane_for_processor(),
                        provider_client=object(),
                        terminal_intents=_NoTerminalIntents(),
                        status_board=_ready_status_board(stop_event=stop),
                        forced_shutdown=asyncio.Event(),
                        pace=AsyncMock(),
                )
                self.assertEqual(result, 1)
                self.assertEqual(statuses, [expected_status])
                expected_logged_facts = dict(expected_facts)
                if expected_status == "held:reconciliation":
                    expected_logged_facts.update(
                        {
                            "identity.implementation_ref": (
                                _ADMISSION_IDENTITY.implementation_ref
                            ),
                            "identity.analysis_kind_ref": (
                                _ADMISSION_IDENTITY.analysis_kind_ref
                            ),
                        }
                    )
                self.assertEqual(
                    [_logged_event(record) for record in logs.records],
                    [("INFO", expected_logged_facts)],
                )
                self.assertNotIn("runner", logs.records[0].getMessage())
                self.assertNotIn(
                    "input_bearing_detail",
                    logs.records[0].getMessage(),
                )

    async def test_terminal_replay_reports_safe_evidence_and_continues(self) -> None:
        execution_attempt_ref = "execution_attempt:sha256:" + "0" * 64
        outcome = ExistingTerminal(
            AttemptStartReceipt(
                provider_attempt_key="attempt",
                execution_attempt_ref=execution_attempt_ref,
                started_at=datetime(2026, 7, 17, tzinfo=UTC),
                disposition=StartDisposition.REPLAYED_SUCCEEDED,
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
            result = await _run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=AsyncMock(),
            )

        self.assertIsNone(result)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "attempt_terminal_replayed",
                        "selection.input_facts.job_ref": "job:first",
                        "receipt.provider_attempt_key": "attempt",
                        "receipt.execution_attempt_ref": execution_attempt_ref,
                        "receipt.disposition.value": "replayed_succeeded",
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
            return True

        with patch(
            "magnet_provider.controller.run_one",
            new=AsyncMock(return_value=InputReadUnavailable()),
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=lambda _path, status: statuses.append(status),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=status_board,
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )

        self.assertEqual(result, 0)
        self.assertEqual(pace_calls, [(status_board.stop_event, 5)])

    async def test_terminal_redelivery_withdraws_and_restores_readiness(
        self,
    ) -> None:
        statuses: list[str] = []
        pace = AsyncMock(return_value=False)
        processor = AsyncMock()
        processor.analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref
        processor.ensure_ready.return_value = True

        async def run_one_with_redelivery(
            _selection: SelectedJob,
            **arguments: object,
        ) -> AttemptCompleteReceipt:
            wait_before_retention = arguments[
                "wait_before_terminal_retention_retry"
            ]
            wait_before_redelivery = arguments[
                "wait_before_terminal_redelivery"
            ]
            wait_before_retirement = arguments[
                "wait_before_terminal_retirement_retry"
            ]
            if not all(
                callable(wait)
                for wait in (
                    wait_before_retention,
                    wait_before_redelivery,
                    wait_before_retirement,
                )
            ):
                raise AssertionError("terminal retry port is not callable")
            retention = TerminalIntentUnavailable(operation="retain", reason="filesystem_unavailable")
            retirement = TerminalIntentUnavailable(operation="clear", reason="directory_sync_failed")
            self.assertTrue(await wait_before_retention(retention))
            self.assertTrue(await wait_before_retention(retention))
            self.assertTrue(await wait_before_redelivery())
            self.assertTrue(await wait_before_redelivery())
            self.assertTrue(await wait_before_retirement(retirement))
            self.assertTrue(await wait_before_retirement(retirement))
            return AttemptCompleteReceipt(
                execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                analysis_result_ref="analysis_result:sha256:" + "1" * 64,
                committed_at=datetime(2026, 7, 17, tzinfo=UTC),
                replayed=True,
            )

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=run_one_with_redelivery,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=lambda _path, value: statuses.append(value),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(processor),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(),
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )

        self.assertIsNone(result)
        self.assertEqual(
            statuses,
            ["unready:terminal_redelivery", "unready:processor", "ready"],
        )
        self.assertEqual(pace.await_count, 6)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "terminal_retention_unavailable",
                        "store_unavailability.operation": "retain",
                        "store_unavailability.reason": "filesystem_unavailable",
                    },
                ),
                (
                    "INFO",
                    {"provider_event": "terminal_delivery_unavailable"},
                ),
                (
                    "INFO",
                    {
                        "provider_event": "terminal_retirement_unavailable",
                        "store_unavailability.operation": "clear",
                        "store_unavailability.reason": "directory_sync_failed",
                    },
                ),
            ],
        )

    async def test_graceful_stop_does_not_abort_terminal_redelivery(self) -> None:
        stop_event = asyncio.Event()
        pace = AsyncMock(return_value=False)

        async def run_one_during_stop(
            _selection: SelectedJob,
            **arguments: object,
        ) -> CompleteReconciliationNeeded:
            wait = arguments["wait_before_terminal_redelivery"]
            if not callable(wait):
                raise AssertionError("redelivery wait is not callable")
            stop_event.set()
            self.assertTrue(await wait())
            return CompleteReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
                provider_attempt_key="attempt",
                execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                terminal_command_sha256="sha256:" + "1" * 64,
            )

        with patch(
            "magnet_provider.controller.run_one",
            side_effect=run_one_during_stop,
        ), patch("magnet_provider.provider_status._replace_status"):
            result = await _run_selected_job(
                _selection("job:first"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(stop_event=stop_event),
                forced_shutdown=asyncio.Event(),
                pace=pace,
            )

        self.assertEqual(result, 1)
        pace.assert_awaited_once_with(None, 5)

    async def test_redelivery_status_failure_reports_released_evidence(
        self,
    ) -> None:
        controller_released = False

        async def run_one_after_failed_status(
            _selection: SelectedJob,
            **arguments: object,
        ) -> CompleteReconciliationNeeded:
            nonlocal controller_released
            wait = arguments["wait_before_terminal_redelivery"]
            if not callable(wait):
                raise AssertionError("redelivery wait is not callable")
            self.assertFalse(await wait())
            controller_released = True
            return CompleteReconciliationNeeded(
                reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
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
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            with self.assertRaises(StatusPublishError):
                await _run_selected_job(
                    _selection("job:first"),
                lane=_running_lane_for_processor(),
                    provider_client=object(),
                    terminal_intents=_NoTerminalIntents(),
                    status_board=_ready_status_board(),
                    forced_shutdown=asyncio.Event(),
                    pace=AsyncMock(),
                )

        self.assertTrue(controller_released)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {"provider_event": "terminal_delivery_unavailable"},
                ),
                (
                    "INFO",
                    {
                        "provider_event": "reconciliation_required",
                        "outcome.provider_attempt_key": "attempt",
                        "reconciliation_stage": "complete",
                        "reconciliation_evidence": "required",
                        "outcome.execution_attempt_ref": (
                            "execution_attempt:sha256:" + "0" * 64
                        ),
                        "outcome.terminal_command_sha256": (
                            "sha256:" + "1" * 64
                        ),
                        "reconciliation_reason": "delivery_commit_possible",
                        "identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                    },
                ),
            ],
        )

    async def test_feed_protocol_failure_is_fatal_before_ready(self) -> None:
        failure = ProviderProtocolFailure(
            ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
        )
        provider = _FeedClient((failure,))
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
                (
                    "INFO",
                    {
                        "provider_event": "fatal_run",
                        "error.reason": (
                            "provider_feed_protocol_failure:unexpected_response"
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
        self.assertEqual(publisher.call_count, 1)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "status_publish_failed"})],
        )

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
        provider = _FeedClient((JobFeedUnavailable(), object()))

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
                "error.reason": "invalid_page_outcome",
            },
        )

    async def test_fatal_status_failure_preserves_classification(self) -> None:
        failure = ProviderProtocolFailure(
            ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
            ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
        )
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
                    _FeedClient((failure,)),
                    asyncio.Event(),
                    Path("/unused"),
                    AsyncMock(),
                )
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(statuses, ["unready:server_a", "unready:fatal"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "fatal_run",
                        "error.reason": (
                            "provider_feed_protocol_failure:unexpected_response"
                        ),
                    },
                ),
                ("INFO", {"provider_event": "status_publish_failed"}),
            ],
        )

    async def test_unexpected_admission_failure_hides_private_text(self) -> None:
        provider = Mock()
        provider.read_job_feed_page = AsyncMock(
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
            [("INFO", {"provider_event": "unexpected_internal_exception"})],
        )


class AnalysisLaneServiceLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_lane_executor_runs_recovery_activation_and_service_in_order(self) -> None:
        events: list[str] = []
        arguments = _lane_executor_arguments()
        activate = Mock(
            side_effect=lambda *_arguments: events.append("bind") or sentinel.lane
        )
        recovery = AsyncMock(side_effect=lambda **_kwargs: events.append("recover"))
        admit = AsyncMock(side_effect=lambda **_kwargs: events.append("admit") or 7)

        with (
            patch("magnet_provider.analysis_lane_service._recover_terminal_intent", recovery),
            patch(
                "magnet_provider.analysis_lane_service.AnalysisLaneService.activate",
                activate,
            ),
            patch("magnet_provider.analysis_lane_service._admit_serially", admit),
        ):
            result = await _run_lane_service(**arguments)

        self.assertEqual(result, 7)
        self.assertEqual(events, ["recover", "bind", "admit"])

    async def test_lane_executor_recovery_exit_does_not_construct_owner(self) -> None:
        for recovery_exit in (0, 1):
            with self.subTest(recovery_exit=recovery_exit):
                resources = _lane_executor_resources()
                recovery = AsyncMock(return_value=recovery_exit)
                with (
                    patch(
                        "magnet_provider.analysis_lane_service._recover_terminal_intent",
                        recovery,
                    ),
                    patch(
                        "magnet_provider.analysis_lane_service.AnalysisLaneService.activate"
                    ) as activate,
                    patch("magnet_provider.analysis_lane_service._admit_serially") as admit,
                    patch(
                        "magnet_provider.analysis_implementation.read_bounded_regular_file"
                    ) as read_binding_document,
                ):
                    result = await _run_lane_service(
                        **_lane_executor_arguments(resources=resources),
                    )

                self.assertEqual(result, recovery_exit)
                activate.assert_not_called()
                admit.assert_not_called()
                read_binding_document.assert_not_called()

    async def test_lane_executor_observed_stop_does_not_construct_owner(self) -> None:
        stop = asyncio.Event()
        resources = _lane_executor_resources()
        arguments = _lane_executor_arguments(
            stop_event=stop, resources=resources
        )

        async def stop_after_recovery(**_kwargs: object) -> None:
            stop.set()

        with (
            patch(
                "magnet_provider.analysis_lane_service._recover_terminal_intent",
                side_effect=stop_after_recovery,
            ),
            patch(
                "magnet_provider.analysis_lane_service.AnalysisLaneService.activate"
            ) as activate,
            patch("magnet_provider.analysis_lane_service._admit_serially") as admit,
        ):
            result = await _run_lane_service(**arguments)

        self.assertEqual(result, 0)
        activate.assert_not_called()
        admit.assert_not_called()

    def test_owner_is_published_before_activation_callback_starts(self) -> None:
        runtime = _ready_runtime()
        configured = _v1_2_spec()
        resources = AnalysisLaneService(
            configured=configured,
            terminal_intents=Mock(),
        )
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
        configured = _v1_2_spec()
        resources = AnalysisLaneService(
            configured=configured,
            terminal_intents=Mock(),
        )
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
            selected: SelectedJob, **arguments: object
        ) -> AttemptCompleteReceipt:
            self.assertIs(selected, selection)
            self.assertEqual(arguments["implementation_ref"], second.identity.implementation_ref)
            self.assertIs(arguments["analysis_processor"], available)
            await processor_waiting.wait()
            return _attempt_complete_receipt()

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
            selected: SelectedJob, **arguments: object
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
            return _attempt_complete_receipt()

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
        first_feed = _FeedClient((JobFeedUnavailable(),))
        second_feed = Mock()

        async def pace(
            interrupt: asyncio.Event | None, _interval: float
        ) -> bool:
            self.assertIs(interrupt, stop)
            feed_waiting.set()
            await stop.wait()
            return True

        async def read_second_feed(**arguments: object) -> JobFeedPage:
            await feed_waiting.wait()
            self.assertEqual(
                arguments,
                {
                    "analysis_kind_ref": second.identity.analysis_kind_ref,
                    "has_provider_execution_attempt": True,
                    "limit": 50,
                    "cursor": None,
                },
            )
            second_polled.set()
            await stop.wait()
            return JobFeedPage(
                has_provider_execution_attempt=True,
                jobs=(),
                next_cursor=None,
            )

        second_feed.read_job_feed_page = AsyncMock(side_effect=read_second_feed)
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
        second_feed.read_job_feed_page.assert_awaited_once()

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
        second_feed = Mock()

        async def reconcile(
            selected: SelectedJob, **arguments: object
        ) -> StartReconciliationNeeded:
            self.assertIs(selected, first_selection)
            self.assertEqual(arguments["implementation_ref"], first.identity.implementation_ref)
            self.assertIs(arguments["analysis_processor"], first_processor)
            return StartReconciliationNeeded("attempt")

        async def poll_after_hold(**arguments: object) -> JobFeedPage:
            await hold_published.wait()
            self.assertEqual(
                arguments,
                {
                    "analysis_kind_ref": second.identity.analysis_kind_ref,
                    "has_provider_execution_attempt": True,
                    "limit": 50,
                    "cursor": None,
                },
            )
            second_polled.set()
            await stop.wait()
            return JobFeedPage(
                has_provider_execution_attempt=True,
                jobs=(),
                next_cursor=None,
            )

        second_feed.read_job_feed_page = AsyncMock(side_effect=poll_after_hold)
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
        second_feed.read_job_feed_page.assert_awaited_once()

    async def test_blocked_lane_recovery_does_not_delay_sibling_activation(
        self,
    ) -> None:
        product = _multi_implementation_product()
        first, second = (item for item in product.implementations)
        stop = asyncio.Event()
        forced_shutdown = asyncio.Event()
        first_recovering = asyncio.Event()
        second_serving = asyncio.Event()

        first_store, second_store = _NoTerminalIntents(), _NoTerminalIntents()
        first_resources = AnalysisLaneService(
            _lane_spec(first, _lane_policy(), Mock()), first_store
        )
        second_resources = AnalysisLaneService(
            _lane_spec(second, _lane_policy(), Mock()), second_store
        )
        second_lane = _running_lane_for_static_implementation(
            second,
            _TrackingProcessor(second.identity.analysis_kind_ref, ready=True),
        )
        provider_client = _CompleteLaneProviderClient()

        async def recover(**arguments: object) -> int | None:
            self.assertIs(arguments["provider_client"], provider_client)
            identity = arguments["identity"]
            if identity is first_resources.identity:
                self.assertIs(arguments["terminal_intents"], first_store)
                first_recovering.set()
                await stop.wait()
                return 0
            self.assertIs(
                identity,
                second_resources.identity,
            )
            self.assertIs(arguments["terminal_intents"], second_store)
            await first_recovering.wait()
            return None

        async def admit(**arguments: object) -> int:
            self.assertFalse(stop.is_set())
            self.assertIs(arguments["lane"], second_lane)
            self.assertIs(arguments["terminal_intents"], second_store)
            second_serving.set()
            await stop.wait()
            return 0

        def operation(
            resources: AnalysisLaneService,
            status_board: ProviderStatusBoard,
        ) -> tuple[str, _TestLaneOperation]:
            async def run(pace: _TestPace) -> int:
                return await _run_lane_service(
                    resources=resources,
                    credential=_signing_credential(),
                    provider_client=provider_client,
                    status_board=status_board,
                    pace=pace,
                    forced_shutdown=forced_shutdown,
                )

            return resources.identity.implementation_ref, run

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
                operation(first_resources, status_board),
                operation(second_resources, status_board),
            )
            with patch(
                "magnet_provider.analysis_lane_service._recover_terminal_intent",
                side_effect=recover,
            ) as recovery_call, patch(
                "magnet_provider.analysis_lane_service.AnalysisLaneService.activate",
                return_value=second_lane,
            ) as activate, patch(
                "magnet_provider.analysis_lane_service._admit_serially",
                side_effect=admit,
            ) as admit_call:
                pace = AsyncMock()
                result = await _run_collection_until(
                    pace,
                    operations,
                    stop,
                    first_recovering,
                    second_serving,
                )

        self.assertEqual(result, 0)
        self.assertEqual(recovery_call.await_count, 2)
        activate.assert_called_once_with(ANY)
        admit_call.assert_awaited_once()
        pace.assert_not_awaited()


class AnalysisLaneForcedLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_terminal_store_reports_first_cause_per_phase(self) -> None:
        claim_outcomes = iter(
            (
                TerminalIntentUnavailable(operation="claim", reason="filesystem_unavailable"),
                TerminalIntentUnavailable(operation="claim", reason="filesystem_unavailable"),
                None,
            )
        )
        load_outcomes = iter(
            (
                TerminalIntentUnavailable(operation="load", reason="pending_sync_failed"),
                TerminalIntentUnavailable(operation="load", reason="record_unreadable"),
                TerminalIntentUnavailable(operation="load", reason="pending_sync_failed"),
                None,
            )
        )

        class Store(_NoTerminalIntents):
            def acquire_runtime_ownership(self) -> None:
                outcome = next(claim_outcomes)
                if outcome is not None:
                    raise outcome

            def load(self) -> None:
                outcome = next(load_outcomes)
                if outcome is not None:
                    raise outcome

        pace = AsyncMock(return_value=False)
        with tempfile.TemporaryDirectory() as directory, self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs, patch(
            "magnet_provider.provider_status._replace_status"
        ) as publish:
            status_path = Path(directory) / "status"
            stop = asyncio.Event()
            result = await _recover_terminal_intent(
                identity=_ADMISSION_IDENTITY,
                terminal_intents=Store(),
                provider_client=object(),
                status_board=_status_board(status_path, stop),
                forced_shutdown=asyncio.Event(),
                poll_interval=5,
                pace=pace,
            )

        self.assertIsNone(result)
        self.assertEqual(pace.await_count, 5)
        publish.assert_called_once_with(status_path, "unready:terminal_redelivery")
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "terminal_intent_store_unavailable",
                        "error.operation": "claim",
                        "error.reason": "filesystem_unavailable",
                    },
                ),
                (
                    "INFO",
                    {
                        "provider_event": "terminal_intent_store_unavailable",
                        "error.operation": "load",
                        "error.reason": "pending_sync_failed",
                    },
                ),
                (
                    "INFO",
                    {"provider_event": "terminal_intent_store_recovered"},
                ),
            ],
        )

    async def test_forced_recovery_defers_without_false_reconciliation(self) -> None:
        intent = _retained_failure_intent()

        class Provider:
            async def read_job_input(self, **_kwargs: object) -> object:
                raise AssertionError("job input was not expected")

            async def start_attempt(self, _command: object) -> object:
                raise AssertionError("attempt start was not expected")

            async def read_execution_attempt(self, _ref: str) -> object:
                raise AssertionError("attempt read was not expected")

            async def report_attempt_progress(self, _command: object) -> object:
                raise AssertionError("progress was not expected")

            async def complete_attempt(self, _command: object) -> object:
                raise AssertionError("complete was not expected")

            async def fail_attempt(self, _command: object) -> object:
                return ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                )

        forced = asyncio.Event()

        async def force_cutoff(
            _interrupt: asyncio.Event | None,
            _interval: float,
        ) -> bool:
            forced.set()
            return True

        with tempfile.TemporaryDirectory() as directory, self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs:
            status_path = Path(directory) / "status"
            stop = asyncio.Event()
            result = await _recover_terminal_intent(
                identity=_ADMISSION_IDENTITY,
                terminal_intents=_LoadedTerminalIntentStore(intent),
                provider_client=Provider(),
                status_board=_status_board(status_path, stop),
                forced_shutdown=forced,
                poll_interval=1,
                pace=force_cutoff,
            )
            status = status_path.read_bytes()

        self.assertEqual(result, 1)
        self.assertNotIn(
            "reconciliation_required",
            [
                _logged_event(record)[1].get("provider_event")
                for record in logs.records
            ],
        )
        self.assertNotIn(
            "fatal_run",
            [
                _logged_event(record)[1].get("provider_event")
                for record in logs.records
            ],
        )
        self.assertEqual(status, b"unready:terminal_redelivery\n")

    async def test_retained_reconciliation_keeps_slot_owner_identity(self) -> None:
        intent = _retained_failure_intent()
        reconciliation = _retained_reconciliation(intent)
        stop = asyncio.Event()
        status_path = Path("/unused")
        hold = AsyncMock(return_value=1)
        arguments = _retained_recovery_arguments(intent, status_path, stop)
        with patch(
            "magnet_provider.terminal_delivery.deliver_retained_terminal_intent",
            new=AsyncMock(return_value=reconciliation),
        ), patch("magnet_provider.analysis_lane_service._hold", new=hold), patch(
            "magnet_provider.provider_status._replace_status"
        ):
            result = await _recover_terminal_intent(
                **arguments
            )

        self.assertEqual(result, 1)
        hold.assert_awaited_once()
        self.assertEqual(
            hold.call_args.args,
            (arguments["status_board"], reconciliation),
        )
        self.assertEqual(hold.call_args.kwargs["identity"], _ADMISSION_IDENTITY)

    async def test_forced_retention_retry_reports_proven_not_committed(
        self,
    ) -> None:
        provider_attempt_key = "magnet-provider.v1:" + "a" * 64
        command = prepare_attempt_fail(
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            failure_code="model_output_invalid",
            failure_message="Terminal command awaiting durable retention.",
        )

        reconciliation = FailReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_PROVEN_NOT_COMMITTED,
            provider_attempt_key=provider_attempt_key,
            execution_attempt_ref=command.execution_attempt_ref,
            terminal_command_sha256=(
                "sha256:" + sha256(command.canonical_body).hexdigest()
            ),
        )
        stop = asyncio.Event()
        forced = asyncio.Event()
        pace_calls: list[tuple[asyncio.Event | None, float]] = []

        async def force_cutoff(
            interrupt: asyncio.Event | None,
            interval: float,
        ) -> bool:
            pace_calls.append((interrupt, interval))
            forced.set()
            stop.set()
            return True

        async def retention_cutoff(
            _selection: SelectedJob,
            **arguments: object,
        ) -> object:
            wait_before_retry = arguments[
                "wait_before_terminal_retention_retry"
            ]
            if not callable(wait_before_retry):
                raise AssertionError("terminal retry callback is not callable")
            retry = await wait_before_retry(
                TerminalIntentUnavailable(operation="retain", reason="filesystem_unavailable")
            )
            self.assertFalse(retry)
            raise FatalRunError(
                "terminal_intent_retention_filesystem_unavailable",
                reconciliation=reconciliation,
            )

        statuses: list[str] = []
        with patch(
            "magnet_provider.controller.run_one",
            side_effect=retention_cutoff,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=lambda _path, status: statuses.append(status),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_selected_job(
                _selection("job:one"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(stop_event=stop),
                forced_shutdown=forced,
                pace=force_cutoff,
            )

        self.assertEqual(result, 1)
        self.assertEqual(pace_calls, [(None, 5)])
        self.assertEqual(statuses, ["unready:terminal_redelivery"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "terminal_retention_unavailable",
                        "store_unavailability.operation": "retain",
                        "store_unavailability.reason": "filesystem_unavailable",
                    },
                ),
                (
                    "INFO",
                    {
                        "provider_event": "reconciliation_required",
                        "outcome.provider_attempt_key": provider_attempt_key,
                        "reconciliation_stage": "fail",
                        "reconciliation_evidence": "required",
                        "outcome.execution_attempt_ref": (
                            command.execution_attempt_ref
                        ),
                        "outcome.terminal_command_sha256": (
                            "sha256:"
                            + sha256(command.canonical_body).hexdigest()
                        ),
                        "reconciliation_reason": (
                            "delivery_proven_not_committed"
                        ),
                        "identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                    },
                ),
            ],
        )

    async def test_forced_retirement_retry_defers_durable_intent(
        self,
    ) -> None:
        stop = asyncio.Event()
        forced = asyncio.Event()
        pace_calls: list[tuple[asyncio.Event | None, float]] = []

        async def force_cutoff(
            interrupt: asyncio.Event | None,
            interval: float,
        ) -> bool:
            pace_calls.append((interrupt, interval))
            forced.set()
            stop.set()
            return True

        async def retirement_cutoff(
            _selection: SelectedJob,
            **arguments: object,
        ) -> object:
            wait_before_retry = arguments[
                "wait_before_terminal_retirement_retry"
            ]
            if not callable(wait_before_retry):
                raise AssertionError("terminal retry callback is not callable")
            await wait_before_retry(
                TerminalIntentUnavailable(operation="clear", reason="filesystem_unavailable")
            )
            raise AssertionError("forced retirement cutoff did not stop")

        statuses: list[str] = []
        with patch(
            "magnet_provider.controller.run_one",
            side_effect=retirement_cutoff,
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=lambda _path, status: statuses.append(status),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_selected_job(
                _selection("job:one"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=_NoTerminalIntents(),
                status_board=_ready_status_board(stop_event=stop),
                forced_shutdown=forced,
                pace=force_cutoff,
            )

        self.assertEqual(result, 1)
        self.assertEqual(pace_calls, [(None, 5)])
        self.assertEqual(statuses, ["unready:terminal_redelivery"])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "terminal_retirement_unavailable",
                        "store_unavailability.operation": "clear",
                        "store_unavailability.reason": "filesystem_unavailable",
                    },
                )
            ],
        )

    async def test_forced_live_delivery_defers_without_false_reconciliation(
        self,
    ) -> None:
        command = prepare_attempt_fail(
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            failure_code="model_output_invalid",
            failure_message="Retained terminal command.",
        )
        intent = TerminalIntent(
            server_a_origin="https://api.example.test",
            provider_ref="provider:nmr-core",
            provider_attempt_key="magnet-provider.v1:" + "a" * 64,
            job_ref="job:one",
            command=command,
        )

        class Store(_NoTerminalIntents):
            def load(self) -> TerminalIntent:
                return intent

        evidence = FailReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=command.execution_attempt_ref,
            terminal_command_sha256=(
                "sha256:" + sha256(command.canonical_body).hexdigest()
            ),
        )
        forced = asyncio.Event()
        forced.set()
        reconciliation_required = Mock()
        loaded = ProviderEventLogging.load()
        event_logging = ProviderEventLogging(
            _destinations={
                **loaded._destinations,
                _events.ReconciliationRequired: reconciliation_required,
            }
        )
        with patch(
            "magnet_provider.controller.run_one",
            new_callable=AsyncMock,
            side_effect=FatalRunError(
                "provider_fail_delivery_exception",
                reconciliation=evidence,
            ),
        ), patch(
            "magnet_provider.analysis_lane_service.ProviderEventLogging.load",
            return_value=event_logging,
        ):
            result = await _run_selected_job(
                _selection("job:one"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=Store(),
                status_board=_ready_status_board(),
                forced_shutdown=forced,
                pace=AsyncMock(),
            )

        self.assertEqual(result, 1)
        reconciliation_required.assert_not_called()

    async def test_forced_live_delivery_preserves_mismatched_evidence(
        self,
    ) -> None:
        command = prepare_attempt_fail(
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            failure_code="model_output_invalid",
            failure_message="Retained terminal command.",
        )
        intent = TerminalIntent(
            server_a_origin="https://api.example.test",
            provider_ref="provider:nmr-core",
            provider_attempt_key="magnet-provider.v1:" + "a" * 64,
            job_ref="job:one",
            command=command,
        )

        class Store(_NoTerminalIntents):
            def load(self) -> TerminalIntent:
                return intent

        evidence = FailReconciliationNeeded(
            reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
            provider_attempt_key=intent.provider_attempt_key,
            execution_attempt_ref=command.execution_attempt_ref,
            terminal_command_sha256="sha256:" + "c" * 64,
        )
        stop = asyncio.Event()
        forced = asyncio.Event()
        forced.set()

        def publish(_path: Path, status: str) -> None:
            if status == "held:reconciliation":
                stop.set()

        with patch(
            "magnet_provider.controller.run_one",
            new_callable=AsyncMock,
            side_effect=FatalRunError(
                "provider_fail_delivery_exception",
                reconciliation=evidence,
            ),
        ), patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=publish,
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            result = await _run_selected_job(
                _selection("job:one"),
                lane=_running_lane_for_processor(),
                provider_client=object(),
                terminal_intents=Store(),
                status_board=_ready_status_board(stop_event=stop),
                forced_shutdown=forced,
                pace=AsyncMock(),
            )

        self.assertEqual(result, 1)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "reconciliation_required",
                        "outcome.provider_attempt_key": (
                            intent.provider_attempt_key
                        ),
                        "reconciliation_stage": "fail",
                        "reconciliation_evidence": "required",
                        "outcome.execution_attempt_ref": (
                            command.execution_attempt_ref
                        ),
                        "outcome.terminal_command_sha256": (
                            "sha256:" + "c" * 64
                        ),
                        "reconciliation_reason": "delivery_commit_possible",
                        "identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                    },
                )
            ],
        )

    def test_replay_proof_reports_untrusted_terminal_store(self) -> None:
        class Store(_NoTerminalIntents):
            def load(self) -> None:
                raise TerminalIntentError(
                    operation="load",
                    reason="record_unreadable",
                )

        event_logging = ProviderEventLogging.load()
        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            retained = _retains_exact_replayable_terminal_reconciliation(
                Store(),
                None,
                event_logging=event_logging,
                job_ref="job:one",
            )

        self.assertFalse(retained)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "WARNING",
                    {
                        "provider_event": "terminal_intent_store_failed",
                        "error.operation": "load",
                        "error.reason": "record_unreadable",
                    },
                )
            ],
        )


def _v1_2_preparation_failure(
    reader: Mock,
) -> AnalysisImplementationPreparationStartupError:
    with patch(
        "magnet_provider.analysis_lane_service._load_failure_policy",
        return_value=_FIXTURE_FAILURE_POLICY,
    ), patch(
        "magnet_provider.analysis_implementation.read_bounded_regular_file", new=reader
    ):
        try:
            _prepare_lane_activation(_v1_2_spec(), _signing_credential())
        except AnalysisImplementationPreparationStartupError as error:
            return error
    raise AssertionError("implementation preparation unexpectedly succeeded")


class _FeedClient:
    def __init__(self, pages: tuple[object, ...]) -> None:
        self._pages = iter(pages)
        self.reads = 0
        self.views: list[bool] = []

    async def read_job_feed_page(self, **kwargs: object) -> object:
        self.reads += 1
        view = kwargs["has_provider_execution_attempt"]
        assert type(view) is bool
        self.views.append(view)
        page = next(self._pages)
        if type(page) is JobFeedPage:
            self.assert_view(page, view)
        return page

    @staticmethod
    def assert_view(page: JobFeedPage, requested: bool) -> None:
        if page.has_provider_execution_attempt is not requested:
            raise AssertionError("fake feed page does not match requested view")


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
            provider_client=provider_client,
            terminal_intents=_NoTerminalIntents(),
            status_board=status_board,
            forced_shutdown=forced_shutdown,
            pace=pace,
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
        terminal_state_slot="terminal-intent.fixture.v1.json",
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


def _v1_2_spec() -> ConfiguredAnalysisLane:
    spec, = PRODUCT.configure(_CONFIG.encode("utf-8")).lanes
    return spec


def _multi_implementation_product() -> ProviderProduct:
    first = _unopened_implementation()
    second = replace(
        _unopened_implementation(),
        identity=AnalysisImplementationIdentity(
            "fixture_two",
            "fixture_two_analysis",
        ),
        terminal_state_slot="terminal-intent.fixture-two.v1.json",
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


def _selection(job_ref: str) -> SelectedJob:
    return SelectedJob(
        input_facts=AdmittedFeedInputFacts(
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
) -> SelectedJob:
    return replace(
        _selection(job_ref),
        analysis_kind_ref=implementation.identity.analysis_kind_ref,
    )


def _attempt_complete_receipt() -> AttemptCompleteReceipt:
    return AttemptCompleteReceipt(
        execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
        analysis_result_ref="analysis_result:sha256:" + "1" * 64,
        committed_at=datetime(2026, 7, 26, tzinfo=UTC),
        replayed=False,
    )


def _job_cancelled() -> JobCancelled:
    return JobCancelled(
        provider_attempt_key="magnet-provider.v1:" + "2" * 64,
        execution_attempt_ref="execution_attempt:sha256:" + "3" * 64,
    )


def _completion_feed(selection: SelectedJob) -> _FeedClient:
    return _FeedClient(
        (
            JobFeedPage(
                has_provider_execution_attempt=True,
                jobs=(selection,),
                next_cursor=None,
            ),
            JobFeedPage(
                has_provider_execution_attempt=False,
                jobs=(),
                next_cursor=None,
            ),
        )
    )


class _NoTerminalIntents:
    def __init__(self, events: list[str] | None = None) -> None:
        self._events = events

    def acquire_runtime_ownership(self) -> None:
        if self._events is not None:
            self._events.append("terminal_claim")

    def load(self) -> None:
        if self._events is not None:
            self._events.append("terminal_load")
        return None

    def retain(self, **_arguments: object) -> object:
        raise AssertionError("terminal intent retain was not expected")

    def clear(self, _intent: object, /) -> None:
        raise AssertionError("terminal intent clear was not expected")

    def close(self) -> None:
        if self._events is not None:
            self._events.append("terminal_close")


class _CompleteLaneProviderClient:
    async def read_job_feed_page(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("provider client port was not expected")

    async def read_job_input(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("provider client port was not expected")

    async def start_attempt(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("provider client port was not expected")

    async def read_execution_attempt(
        self, *_args: object, **_kwargs: object
    ) -> object:
        raise AssertionError("provider client port was not expected")

    async def report_attempt_progress(
        self, *_args: object, **_kwargs: object
    ) -> object:
        raise AssertionError("provider client port was not expected")

    async def complete_attempt(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("provider client port was not expected")

    async def fail_attempt(self, *_args: object, **_kwargs: object) -> object:
        raise AssertionError("provider client port was not expected")


class _LoadedTerminalIntentStore(_NoTerminalIntents):
    def __init__(self, intent: TerminalIntent) -> None:
        super().__init__()
        self._intent = intent

    def load(self) -> TerminalIntent:
        return self._intent


def _retained_failure_intent() -> TerminalIntent:
    command = prepare_attempt_fail(
        execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
        failure_code="model_output_invalid",
        failure_message="Retained terminal command.",
    )
    return TerminalIntent(
        server_a_origin="https://api.example.test",
        provider_ref="provider:test",
        provider_attempt_key="magnet-provider.v1:" + "a" * 64,
        job_ref="job:test",
        command=command,
    )


def _retained_reconciliation(intent: TerminalIntent) -> FailReconciliationNeeded:
    return FailReconciliationNeeded(
        reason=TerminalReconciliationReason.DELIVERY_COMMIT_POSSIBLE,
        provider_attempt_key=intent.provider_attempt_key,
        execution_attempt_ref=intent.command.execution_attempt_ref,
        terminal_command_sha256="sha256:" + "c" * 64,
    )


def _retained_recovery_arguments(
    intent: TerminalIntent,
    status_path: Path,
    stop: asyncio.Event,
) -> dict[str, object]:
    return {
        "identity": _ADMISSION_IDENTITY,
        "terminal_intents": _LoadedTerminalIntentStore(intent),
        "provider_client": _CompleteLaneProviderClient(),
        "status_board": _status_board(status_path, stop),
        "forced_shutdown": asyncio.Event(),
        "poll_interval": 1,
        "pace": AsyncMock(),
    }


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
        "provider_client": _CompleteLaneProviderClient(),
        "status_board": _status_board(Path("/unused"), stop),
        "pace": AsyncMock(),
        "forced_shutdown": asyncio.Event(),
    }


async def _run_lane_service(**arguments: object) -> int:
    service = arguments.pop("resources")
    if not isinstance(service, AnalysisLaneService):
        raise AssertionError("lane service must retain its exact owner")
    return await service.run(**arguments)


def _lane_executor_resources() -> AnalysisLaneService:
    return AnalysisLaneService(
        _lane_spec(E01_IMPLEMENTATION, _lane_policy(), Mock()),
        _NoTerminalIntents(),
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
        "provider_client": provider,
        "terminal_intents": _NoTerminalIntents(),
        "status_board": _status_board(status, stop),
        "forced_shutdown": asyncio.Event(),
        "pace": pace,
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


def _signing_credential() -> ProviderSigningCredential:
    return ProviderSigningCredential(
        profile="run",
        provider_ref="provider:nmr-core",
        credential_ref="credential:run-nmr-core-ed25519",
        private_key=Ed25519PrivateKey.generate(),
    )


_CONFIG = """\
schema_id = "magnet.provider.process.config.v1-2"
product_id = "default"

[server_a]
origin = "https://api.example.test"
http_io_timeout_seconds = 30

[shutdown]
drain_timeout_seconds = 330

[hello]
display_name = "Fixture provider"
description = "Fixture service"
publication_interval_seconds = 60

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
