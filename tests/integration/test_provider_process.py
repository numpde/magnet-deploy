"""Prove process-root composition, readiness, recovery, and bounded shutdown."""

from __future__ import annotations

import ast
import asyncio
from base64 import b64encode
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
import io
import json
import logging
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from typing import cast
from unittest.mock import ANY, AsyncMock, call, Mock, patch, sentinel

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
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
    AnalysisImplementationPreparer,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.analysis_lane import ConfiguredAnalysisLane, RunningAnalysisLane
from magnet_provider.controller import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    AnalysisProcessorUnavailable,
    AnalysisReconciliationNeeded,
    AnalysisReconciliationReason,
    CompleteReconciliationNeeded,
    DriftingCompleteResponseEvidence,
    DriftingFailResponseEvidence,
    DriftingStartResponseEvidence,
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptUnavailable,
    ExistingInProgress,
    ExistingTerminal,
    FailReconciliationNeeded,
    FatalRunError,
    InputReadUnavailable,
    InvalidCompleteResponseEvidence,
    InvalidFailResponseEvidence,
    InvalidStartResponseEvidence,
    JobCancelled,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
    RunAuthority,
    SelectedJob,
    SelectionNotAdmitted,
    StartConflict,
    StartReconciliationNeeded,
    StaleSelection,
    TerminalReconciliationReason,
)
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_IMPLEMENTATION,
)
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeCleanupError,
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
)
from magnet_provider.job_feed import JobFeedPage, JobFeedUnavailable
from magnet_provider.job_input import AdmittedFeedInputFacts
from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
)
from magnet_provider.provider_process import (
    _InvalidAnalysisRuntimeOwnerStartupError,
    _AnalysisImplementationPreparationStartupError,
    _AnalysisLaneResources,
    _OperationExitedEarly,
    _ProviderStatusBoard,
    _ProcessOperationFailed,
    _StartupValidationError,
    _StatusPublishError,
    _admit_serially,
    _activate_analysis_lane,
    _close_server_and_implementations,
    _close_terminal_intent_stores,
    _configure_process_logging,
    _construct_run_authority,
    _join_cleanup_task,
    _load_failure_policy,
    _load_config,
    _load_startup_inputs,
    _load_server_tls_trust,
    _load_signing_credential,
    _prepare_analysis_implementation,
    _prepare_lane_activation,
    _prepare_product_hello,
    _prepare_provider_http_profile,
    main,
    _publish_provider_hello,
    _publish_status,
    _read_regular_file,
    _read_status,
    _report_cleanup_failure,
    _retains_exact_replayable_terminal_reconciliation,
    _run_analysis_lane,
    _run_process_operations,
    _run_provider,
    _run_selected_job,
    _run_with_shutdown_drain,
    _recover_terminal_intent,
    _join_task,
    _validate_startup,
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


_RUNTIME_ORDER_EVENTS = (
    "terminal_recovery",
    "failure_policy",
    "prepare_activation",
    "authority",
    "construct",
    "activate",
    "admit",
)
_FIXTURE_IDENTITY = AnalysisImplementationIdentity(
    "fixture",
    "fixture_analysis",
    "fixture_runner",
    "fixture.runner.v1",
)
_TestPace = Callable[[asyncio.Event | None, float], Awaitable[bool]]
_TestLaneOperation = Callable[[_TestPace], Awaitable[int]]
_ADMISSION_IDENTITY = E01_IMPLEMENTATION.identity
_FIXTURE_FAILURE_POLICY = AnalysisFailurePolicy(
    rules=(AnalysisFailureRule("fixture_failure", None),)
)


class ProviderStartupInputTests(unittest.IsolatedAsyncioTestCase):
    def test_startup_stages_are_open_but_log_safe(self) -> None:
        future = _StartupValidationError(
            stage="future_stage",
            detail="safe detail",
        )
        self.assertEqual(future.stage, "future_stage")

        for stage in (True, "", "Upper", "with space", "line\nbreak", "a" * 65):
            with self.subTest(stage=stage), self.assertRaisesRegex(
                ValueError,
                "bounded safe token",
            ):
                _StartupValidationError(
                    stage=stage,
                    detail="safe detail",
                )

    def test_cleanup_deduplication_is_implementation_scoped(self) -> None:
        failures = set()
        first = E01_IMPLEMENTATION.identity
        second = _FIXTURE_IDENTITY
        event_logging = ProviderEventLogging.load()
        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            for owner in (first, first, second):
                _report_cleanup_failure(
                    failures,
                    event_logging=event_logging,
                    operation="runner_close",
                    identity=owner,
                    resource_name="runtime",
                )

        self.assertCountEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "runner_close",
                        **_cleanup_facts(E01_IMPLEMENTATION.identity),
                    },
                ),
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "runner_close",
                        **_cleanup_facts(_FIXTURE_IDENTITY),
                    },
                ),
            ],
        )

    def test_run_command_passes_the_named_drain_bound(self) -> None:
        product = _product()
        with patch(
            "magnet_provider.provider_process._run_provider",
            new_callable=AsyncMock,
            return_value=0,
        ) as run_provider, patch(
            "magnet_provider.provider_process._configure_process_logging"
        ) as configure_process_logging:
            exit_code = main(
                product,
                [
                    "run",
                    "/example/provider.toml",
                    "--maximum-shutdown-drain-seconds",
                    "123.5",
                ]
            )

        self.assertEqual(exit_code, 0)
        configure_process_logging.assert_called_once_with()
        run_provider.assert_awaited_once_with(
            product,
            Path("/example/provider.toml"),
            maximum_shutdown_drain_seconds=123.5,
        )

    def test_process_logging_separates_package_events_from_dependencies(self) -> None:
        root_logger = logging.getLogger()
        provider_logger = logging.getLogger("magnet_provider")
        dependency_logger = logging.getLogger("dependency.logging_probe")
        root_handlers = tuple(root_logger.handlers)
        provider_handlers = tuple(provider_logger.handlers)
        root_level = root_logger.level
        provider_level = provider_logger.level
        provider_propagate = provider_logger.propagate
        dependency_level = dependency_logger.level
        for handler in root_handlers:
            root_logger.removeHandler(handler)
        for handler in provider_handlers:
            provider_logger.removeHandler(handler)

        output = io.StringIO()
        try:
            with patch.object(sys, "stderr", output):
                _configure_process_logging()
                dependency_logger.setLevel(logging.INFO)
                logging.getLogger("magnet_provider.logging_probe").debug(
                    "provider_event=logging_debug_probe"
                )
                logging.getLogger("magnet_provider.logging_probe").info(
                    "provider_event=logging_probe"
                )
                dependency_logger.info("GET https://secret.example/private")
                dependency_logger.warning("dependency_warning")
        finally:
            for handler in tuple(root_logger.handlers):
                root_logger.removeHandler(handler)
                handler.close()
            for handler in tuple(provider_logger.handlers):
                provider_logger.removeHandler(handler)
                handler.close()
            for handler in root_handlers:
                root_logger.addHandler(handler)
            for handler in provider_handlers:
                provider_logger.addHandler(handler)
            root_logger.setLevel(root_level)
            provider_logger.setLevel(provider_level)
            provider_logger.propagate = provider_propagate
            dependency_logger.setLevel(dependency_level)

        lines = output.getvalue().splitlines()
        self.assertEqual(
            lines,
            [
                "DEBUG provider_event=logging_debug_probe",
                "INFO provider_event=logging_probe",
                "WARNING dependency_warning",
            ],
        )

    def test_invalid_drain_bound_is_usage_not_a_process_failure(self) -> None:
        with patch(
            "magnet_provider.provider_process._run_provider",
            new_callable=AsyncMock,
        ) as run_provider, patch(
            "magnet_provider.provider_process._usage",
            return_value=2,
        ) as usage:
            with self.assertNoLogs("magnet_provider"):
                exit_code = main(
                    _product(),
                    [
                        "run",
                        "/example/provider.toml",
                        "--maximum-shutdown-drain-seconds",
                        "not-a-number",
                    ]
                )

        self.assertEqual(exit_code, 2)
        usage.assert_called_once_with("provider-product")
        run_provider.assert_not_awaited()

    def test_validate_startup_command_uses_the_named_drain_bound(self) -> None:
        product = _product()
        with patch(
            "magnet_provider.provider_process._validate_startup",
            new_callable=AsyncMock,
            return_value=0,
        ) as validate_startup, patch(
            "magnet_provider.provider_process._configure_process_logging"
        ):
            exit_code = main(
                product,
                [
                    "validate-startup",
                    "/example/provider.toml",
                    "--maximum-shutdown-drain-seconds",
                    "123.5",
                ]
            )

        self.assertEqual(exit_code, 0)
        validate_startup.assert_awaited_once_with(
            product,
            Path("/example/provider.toml"),
            maximum_shutdown_drain_seconds=123.5,
        )

    def test_validate_startup_reports_bounded_analysis_implementation_preparation(self) -> None:
        with patch(
            "magnet_provider.provider_process._validate_startup",
            new_callable=AsyncMock,
            side_effect=_AnalysisImplementationPreparationStartupError(
                _FIXTURE_IDENTITY,
                AnalysisImplementationPreparationError(
                    stage="endpoint_specs",
                    reason="invalid_configuration",
                ),
            ),
        ), patch(
            "magnet_provider.provider_process._configure_process_logging"
        ), self.assertLogs(
            "magnet_provider",
            level="ERROR",
        ) as logs:
            exit_code = main(
                _product(),
                [
                    "validate-startup",
                    "/example/provider.toml",
                    "--maximum-shutdown-drain-seconds",
                    "45",
                ]
            )

        self.assertEqual(exit_code, 2)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "ERROR",
                    {
                        "provider_event": "startup_validation_failed",
                        "error.stage": "analysis_implementation_preparation",
                        "error.identity.implementation_ref": "fixture",
                        "error.identity.analysis_kind_ref": "fixture_analysis",
                        "error.preparation_stage": "endpoint_specs",
                        "error.detail": "invalid_configuration",
                    },
                )
            ],
        )

    def test_invalid_failure_policy_has_bounded_implementation_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            policy_path = Path(temporary) / "analysis_failure_policy.toml"
            policy_path.write_text("not valid TOML =", encoding="utf-8")
            implementation = replace(
                E01_IMPLEMENTATION,
                failure_policy_path=policy_path,
            )
            with self.assertRaises(_AnalysisImplementationPreparationStartupError) as raised:
                _prepare_lane_activation(
                    _lane_spec(implementation, _lane_policy(), Mock()),
                    _signing_credential(),
                )

        self.assertIs(raised.exception.identity, implementation.identity)
        self.assertEqual(raised.exception.stage, "analysis_implementation_preparation")
        self.assertEqual(raised.exception.preparation_stage, "failure_policy")
        self.assertEqual(raised.exception.detail, "invalid_configuration")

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
            "magnet_provider.provider_process._read_regular_file",
            return_value=b"fixture",
        ), self.assertRaises(ValueError) as raised:
            _load_failure_policy(implementation)

        self.assertIs(raised.exception, failure)

    def test_unreadable_failure_policy_has_implementation_evidence(self) -> None:
        implementation = _fixture_implementation()

        with patch(
            "magnet_provider.provider_process._read_regular_file",
            side_effect=ValueError("provider local file is unreadable"),
        ), self.assertRaises(_AnalysisImplementationPreparationStartupError) as raised:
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
            _lane_policy(),
            generation_id="lane-generation",
            generation_scope=scope,
        )
        credential = _signing_credential()
        authority = _construct_run_authority(
            E01_IMPLEMENTATION,
            policy,
            credential,
            _FIXTURE_FAILURE_POLICY,
        )

        self.assertEqual(authority.generation.provider_ref, credential.provider_ref)
        self.assertEqual(
            authority.generation.analysis_kind_ref,
            E01_IMPLEMENTATION.identity.analysis_kind_ref,
        )
        self.assertEqual(authority.generation.generation_id, "lane-generation")
        self.assertIs(authority.generation.scope, scope)

    def test_analysis_implementation_preparation_failure_retains_safe_owner_evidence(self) -> None:
        implementation = _fixture_implementation()
        spec = _lane_spec(
            implementation,
            _lane_policy(),
            Mock(
                side_effect=AnalysisImplementationPreparationError(
                    stage="endpoint_specs",
                    reason="invalid_configuration",
                )
            ),
        )

        with self.assertRaises(_AnalysisImplementationPreparationStartupError) as raised:
            _prepare_analysis_implementation(spec)

        self.assertEqual(raised.exception.stage, "analysis_implementation_preparation")
        self.assertIs(raised.exception.identity, implementation.identity)
        self.assertEqual(raised.exception.preparation_stage, "endpoint_specs")

    def test_untyped_analysis_implementation_preparation_failure_remains_fatal(self) -> None:
        failure = ValueError("private unclassified binding defect")
        implementation = _fixture_implementation()
        spec = _lane_spec(
            implementation, _lane_policy(), Mock(side_effect=failure)
        )

        with self.assertRaises(ValueError) as raised:
            _prepare_analysis_implementation(spec)

        self.assertIs(raised.exception, failure)

    def test_product_command_renders_startup_failure_to_the_operator(self) -> None:
        result = subprocess.run(
            [
                "magnet-provider-product",
                "validate-startup",
                "/private/missing-provider.toml",
                "--maximum-shutdown-drain-seconds",
                "330",
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("provider_event='startup_validation_failed'", result.stderr)
        self.assertIn("error.stage='provider_config'", result.stderr)
        self.assertIn("provider local file is unreadable", result.stderr)
        self.assertNotIn("/private/missing-provider.toml", result.stderr)

    def test_product_command_owns_its_usage_name(self) -> None:
        result = subprocess.run(
            ["magnet-provider-product", "bad"],
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("magnet-provider-product", result.stderr)

    async def test_validates_candidate_inputs_without_network_requests(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "provider.toml"
            config_path.write_text(_CONFIG, encoding="utf-8")
            credential_path = root / "provider.signing.private.json"
            credential_path.write_bytes(_credential(Ed25519PrivateKey.generate()))
            interpreter_directory = root / "openai-chat-completions.d"
            interpreter_directory.mkdir()
            (interpreter_directory / "10-only.toml").write_text(
                '\n'.join(
                    (
                        'id = "only"',
                        'base_url = "https://models.example/v1"',
                        'api_key = "test-secret"',
                        'model = "test-model"',
                        '',
                    )
                ),
                encoding="utf-8",
            )
            with patch(
                "magnet_provider.provider_process._SIGNING_CREDENTIAL_PATH",
                credential_path,
            ), patch(
                "magnet_provider.analysis_implementation.read_bounded_regular_file",
                return_value=_E01_BINDING_CONFIG.encode("utf-8"),
            ), patch.object(
                e01_binding,
                "_INTERPRETER_CONFIG_PATH",
                interpreter_directory,
            ), patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.binding._endpoint_specs",
                wraps=e01_binding._endpoint_specs,
            ) as prepare_activation_plan, patch.object(
                e01_binding,
                "E01Runtime",
            ) as construct_runtime, patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.binding."
                "bind_openai_chat_endpoints"
            ) as bind_endpoints, patch(
                "magnet_provider.provider_process.httpx.AsyncClient"
            ) as construct_http, patch(
                "magnet_provider.provider_process.ProviderHttpClient"
            ) as construct_provider:
                with self.assertLogs("magnet_provider", logging.INFO) as logs:
                    exit_code = await _validate_startup(
                        PRODUCT,
                        config_path,
                        maximum_shutdown_drain_seconds=330,
                    )

        self.assertEqual(exit_code, 0)
        prepare_activation_plan.assert_called_once_with()
        construct_runtime.assert_not_called()
        bind_endpoints.assert_not_called()
        construct_http.assert_not_called()
        construct_provider.assert_not_called()
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "startup_validated",
                        "product.product_id": "default",
                        "plan.config_schema_id": (
                            "magnet.provider.process.config.v1-2"
                        ),
                    },
                )
            ],
        )

    async def test_preflight_checks_shared_channel_before_product_inputs(self) -> None:
        events: list[str] = []
        config = _process_plan(drain_timeout=330)
        credential = _signing_credential()

        def record(name: str, result: object) -> Callable[..., object]:
            return lambda *_args: events.append(name) or result

        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(config, credential),
        ), patch(
            "magnet_provider.provider_process._load_server_tls_trust",
            side_effect=record("tls", True),
        ), patch(
            "magnet_provider.provider_process._prepare_provider_http_profile",
            side_effect=record("profile", object()),
        ), patch(
            "magnet_provider.provider_process._prepare_product_hello",
            side_effect=record("hello", object()),
        ), patch(
            "magnet_provider.provider_process._prepare_lane_activation",
            side_effect=record("implementation", (object(), object())),
        ):
            result = await _validate_startup(
                _product(), Path("/unused"), maximum_shutdown_drain_seconds=330
            )

        self.assertEqual(result, 0)
        self.assertEqual(events[:2], ["tls", "profile"])
        self.assertCountEqual(events[2:], ["hello", "implementation"])

    def test_escaped_process_failure_uses_content_free_event(self) -> None:
        arguments = [
            "run",
            "/private/provider.toml",
            "--maximum-shutdown-drain-seconds",
            "330",
        ]
        with patch(
            "magnet_provider.provider_process._run_provider",
            new_callable=AsyncMock,
            side_effect=RuntimeError("private startup or runtime detail"),
        ), patch(
            "magnet_provider.provider_process._configure_process_logging"
        ), self.assertLogs(
            "magnet_provider",
            level="ERROR",
        ) as logs:
            exit_code = main(_product(), arguments)

        self.assertEqual(exit_code, 2)
        self.assertEqual(
            [
                (record.levelname, record.getMessage())
                for record in logs.records
            ],
            [("ERROR", "provider_event='process_failed'")],
        )

    def test_config_shape_errors_remain_bounded(self) -> None:
        without_observation_policy = _CONFIG.replace(
            "[implementations.e01.attempt_observation]\n"
            "maximum_gap_seconds = 45\n\n",
            "",
        )
        with_unknown_top_level = _CONFIG.replace(
            'product_id = "default"',
            'product_id = "default"\n'
            'private_operator_label = "must-not-appear"',
        )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.toml"
            path.write_text(without_observation_policy, encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError,
                "provider configuration implementation has invalid fields",
            ):
                _load_config(PRODUCT, path, maximum_shutdown_drain_seconds=330)

            path.write_text(with_unknown_top_level, encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                _load_config(PRODUCT, path, maximum_shutdown_drain_seconds=330)

        self.assertEqual(
            str(raised.exception),
            "provider configuration top level has invalid fields",
        )
        self.assertNotIn("private_operator_label", str(raised.exception))
        self.assertNotIn("must-not-appear", str(raised.exception))

    def test_policy_ref_drift_precedes_signing_and_preparation(self) -> None:
        prepare_activation_plan = Mock()
        product = replace(
            PRODUCT,
            implementations=(
                replace(E01_IMPLEMENTATION, prepare=prepare_activation_plan),
            ),
            decode_policy=Mock(
                return_value=DecodedProviderPolicy(
                    config_schema_id="fixture.config.v1",
                    shared=_shared_policy(drain_timeout=330),
                    implementation_policies=(("foreign", _lane_policy()),),
                )
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.toml"
            path.write_bytes(b"ignored by fixture decoder")
            with patch(
                "magnet_provider.provider_process._load_signing_credential"
            ) as load_credential, self.assertRaises(
                _StartupValidationError
            ) as raised:
                _load_startup_inputs(
                    product, path, maximum_shutdown_drain_seconds=330
                )

        self.assertEqual(raised.exception.stage, "provider_config")
        self.assertEqual(
            raised.exception.detail,
            "decoded provider policy implementation refs do not match product",
        )
        load_credential.assert_not_called()
        prepare_activation_plan.assert_not_called()

    def test_loads_exact_config_and_optional_upper_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.toml"
            path.write_text(_CONFIG, encoding="utf-8")
            config = _load_config(
                PRODUCT, path, maximum_shutdown_drain_seconds=330
            )
            self.assertEqual(
                config.shared,
                _shared_policy(drain_timeout=330),
            )
            self.assertEqual(
                config.lanes[0].policy,
                _lane_policy(),
            )
            self.assertIs(
                config.lanes[0].implementation,
                E01_IMPLEMENTATION,
            )
            path.write_text(
                _CONFIG.replace(
                    "not_before = 2026-07-17T00:00:00Z",
                    "not_before = 2026-07-17T00:00:00Z\n"
                    "not_after = 2026-07-18T00:00:00Z",
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                _load_config(
                    PRODUCT, path, maximum_shutdown_drain_seconds=330
                ).lanes[0].policy.generation_scope.not_after,
                datetime(2026, 7, 18, tzinfo=UTC),
            )

            path.write_text(
                _CONFIG.replace(
                    'origin = "https://api.example.test"',
                    'origin = "https://api.example.test"\n'
                    'tls_ca_certificate_path = "/run/config/server-a-ca.crt"',
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                _load_config(
                    PRODUCT,
                    path,
                    maximum_shutdown_drain_seconds=330,
                ).shared.server_a_tls_ca_certificate_path,
                Path("/run/config/server-a-ca.crt"),
            )

    def test_rejects_unknown_fields_boolean_numbers_and_symlinks(self) -> None:
        changes = (
            _CONFIG + "\nunknown = true\n",
            _CONFIG.replace("page_size = 50", "page_size = true"),
            _CONFIG.replace(
                "operational_poll_interval_seconds = 5",
                "operational_poll_interval_seconds = 0",
            ),
            _CONFIG.replace(
                'origin = "https://api.example.test"',
                'origin = "https://api.example.test"\n'
                'tls_ca_certificate_path = "relative-ca.crt"',
            ),
            _CONFIG.replace(
                "maximum_retry_interval_seconds = 60",
                "maximum_retry_interval_seconds = 4",
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "provider.toml"
            for content in changes:
                path.write_text(content, encoding="utf-8")
                with self.assertRaises((TypeError, ValueError)):
                    _load_config(
                        PRODUCT, path, maximum_shutdown_drain_seconds=330
                    )
            target = root / "target.toml"
            target.write_text(_CONFIG, encoding="utf-8")
            path.unlink()
            path.symlink_to(target)
            with self.assertRaises(ValueError):
                _load_config(PRODUCT, path, maximum_shutdown_drain_seconds=330)

    def test_local_reader_preserves_bounded_error_messages(self) -> None:
        cases = (
            (LocalInputFailureReason.TOO_LARGE, "provider local file is too large"),
            (LocalInputFailureReason.UNREADABLE, "provider local file is unreadable"),
            (LocalInputFailureReason.NOT_REGULAR, "provider local file is unreadable"),
        )
        for reason, message in cases:
            with self.subTest(reason=reason.value), patch(
                "magnet_provider.provider_process.read_bounded_regular_file",
                side_effect=LocalInputSnapshotError(reason),
            ):
                with self.assertRaisesRegex(ValueError, f"^{message}$"):
                    _read_regular_file(Path("unused"), maximum_bytes=16)

    def test_server_a_local_trust_fails_at_its_startup_boundary(self) -> None:
        config = replace(
            _process_plan(drain_timeout=330).shared,
            server_a_tls_ca_certificate_path=Path("/missing/local-ca.crt"),
        )

        with self.assertRaises(_StartupValidationError) as raised:
            _load_server_tls_trust(config)

        self.assertEqual(raised.exception.stage, "server_a_tls_trust")

    def test_server_a_profile_fails_at_its_startup_boundary(self) -> None:
        config = replace(
            _process_plan(drain_timeout=330).shared,
            server_a_origin="http://api.example.test",
        )
        with self.assertRaises(_StartupValidationError) as raised:
            _prepare_provider_http_profile(config, _signing_credential())

        self.assertEqual(raised.exception.stage, "provider_client")

    def test_enforces_the_deployment_drain_maximum(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.toml"
            for drain_timeout, accepted in ((12, True), (13, False)):
                with self.subTest(drain_timeout=drain_timeout):
                    path.write_text(
                        _CONFIG.replace(
                            "drain_timeout_seconds = 330",
                            f"drain_timeout_seconds = {drain_timeout}",
                        ),
                        encoding="utf-8",
                    )
                    if accepted:
                        config = _load_config(
                            PRODUCT,
                            path,
                            maximum_shutdown_drain_seconds=12,
                        )
                        self.assertEqual(
                            config.shared.shutdown_drain_timeout_seconds, 12
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError,
                            "exceeds its deployment maximum",
                        ):
                            _load_config(
                                PRODUCT,
                                path,
                                maximum_shutdown_drain_seconds=12,
                            )

    def test_product_decoder_cannot_bypass_the_deployment_drain_maximum(
        self,
    ) -> None:
        decoder = Mock(
            return_value=DecodedProviderPolicy(
                config_schema_id="fixture.config.v1",
                shared=_shared_policy(drain_timeout=13),
                implementation_policies=(("e01", _lane_policy()),),
            )
        )
        product = replace(PRODUCT, decode_policy=decoder)

        error = self._startup_config_error(
            product,
            b"ignored by fixture decoder",
            maximum_drain=12,
        )

        self.assertIn("deployment maximum", error.detail)
        decoder.assert_called_once_with(
            b"ignored by fixture decoder",
            expected_product_id=product.product_id,
            expected_implementation_refs=("e01",),
        )

    def _startup_config_error(
        self,
        product: ProviderProduct,
        raw: bytes,
        *,
        maximum_drain: float = 330,
    ) -> _StartupValidationError:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.toml"
            path.write_bytes(raw)
            with patch(
                "magnet_provider.provider_process._load_signing_credential"
            ) as load_credential, self.assertRaises(
                _StartupValidationError
            ) as raised:
                _load_startup_inputs(
                    product,
                    path,
                    maximum_shutdown_drain_seconds=maximum_drain,
                )
        load_credential.assert_not_called()
        self.assertEqual(raised.exception.stage, "provider_config")
        return raised.exception

    def test_signing_credential_proves_identity_key_type_and_pairing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.signing.private.json"
            first_key = Ed25519PrivateKey.generate()
            path.write_bytes(_credential(first_key))
            parsed = _load_signing_credential(path)
            self.assertEqual(parsed.profile, "run")
            self.assertEqual(parsed.provider_ref, "provider:fw-a")
            self.assertEqual(
                parsed.credential_ref,
                "credential:run-fw-a-ed25519",
            )
            self.assertEqual(
                parsed.private_key.public_key().public_bytes(
                    Encoding.Raw,
                    PublicFormat.Raw,
                ),
                first_key.public_key().public_bytes(
                    Encoding.Raw,
                    PublicFormat.Raw,
                ),
            )

            path.write_bytes(
                _credential(first_key, public_key=Ed25519PrivateKey.generate())
            )
            with self.assertRaisesRegex(ValueError, "do not match"):
                _load_signing_credential(path)

    def test_status_replace_is_exact_private_and_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.status"
            _publish_status(path, "ready")
            self.assertEqual(path.read_bytes(), b"ready\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            _publish_status(path, "unready:runner")
            self.assertEqual(path.read_bytes(), b"unready:runner\n")
            self.assertEqual(_read_status(path), "unready:runner")
            self.assertEqual(list(path.parent.glob(".provider.status.*")), [])
            with self.assertRaises(ValueError):
                _publish_status(path, "private-job-state")
            path.write_bytes(b"ready\ntrailing")
            with self.assertRaises(ValueError):
                _read_status(path)

    def test_status_board_derives_one_lane_precedence(self) -> None:
        board = _status_board()
        with patch("magnet_provider.provider_process._publish_status") as publish:
            board.set_runner_ready("e01", False)
            board.set_runner_ready("e01", True)
            board.set_feed_available("e01", True)
            board.set_analysis_available("e01", False)
            board.set_attempt_observation_available("e01", False)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            [
                "unready:runner",
                "unready:server_a",
                "ready",
                "unready:analysis",
                "unready:server_a",
            ],
        )

    def test_status_board_derives_terminal_and_process_precedence(self) -> None:
        board = _ready_status_board()
        with patch("magnet_provider.provider_process._publish_status") as publish:
            board.set_terminal_redelivery("e01", True)
            board.set_hold(
                implementation_ref="e01",
                status="held:reconciliation",
            )
            board.publish_fatal()
            board.publish_stopping()

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            [
                "unready:terminal_redelivery",
                "held:reconciliation",
                "unready:fatal",
                "stopping",
            ],
        )

    def test_status_board_requires_every_lane_to_be_ready(self) -> None:
        board = _ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        with patch("magnet_provider.provider_process._publish_status") as publish:
            board.set_runner_ready("first", False)
            board.set_runner_ready("second", True)
            board.set_feed_available("second", True)
            board.set_runner_ready("first", True)
            board.set_feed_available("first", True)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:runner", "unready:server_a", "ready"],
        )

    def test_status_board_exposes_recovery_before_runtime_activation(self) -> None:
        board = _ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        with patch("magnet_provider.provider_process._publish_status") as publish:
            board.set_terminal_redelivery("first", True)
            board.set_terminal_redelivery("first", False)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:terminal_redelivery", "unready:runner"],
        )

    def test_status_board_reveals_retained_lower_precedence(self) -> None:
        board = _ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        with patch("magnet_provider.provider_process._publish_status") as publish:
            for key in ("first", "second"):
                board.set_runner_ready(key, True)
                board.set_feed_available(key, True)
            publish.reset_mock()
            board.set_analysis_available("second", False)
            board.set_runner_ready("first", False)
            board.set_runner_ready("first", True)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:analysis", "unready:runner", "unready:analysis"],
        )

    def test_status_board_suppresses_same_projection(self) -> None:
        board = _status_board()
        with patch("magnet_provider.provider_process._publish_status") as publish:
            board.set_runner_ready("e01", False)
            board.set_runner_ready("e01", False)

        publish.assert_called_once_with(Path("/unused"), "unready:runner")

    def test_status_board_retries_an_unconfirmed_projection(self) -> None:
        board = _status_board()
        with patch(
            "magnet_provider.provider_process._publish_status",
            side_effect=(_StatusPublishError(), None),
        ) as publish:
            with self.assertRaises(_StatusPublishError):
                board.set_runner_ready("e01", False)
            board.set_runner_ready("e01", False)

        self.assertEqual(publish.call_count, 2)

    def test_status_board_keeps_stopping_monotonic(self) -> None:
        board = _status_board()
        with patch("magnet_provider.provider_process._publish_status") as publish:
            board.set_runner_ready("e01", False)
            board.publish_stopping()
            board.set_runner_ready("e01", True)
            board.publish_fatal()

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:runner", "stopping"],
        )


class ProviderAdmissionTests(unittest.IsolatedAsyncioTestCase):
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
                "magnet_provider.provider_process.run_one",
                side_effect=recovering_run,
            ) as run,
            patch(
                "magnet_provider.provider_process._publish_status",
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
                "unready:runner",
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
                raise _StatusPublishError

        with (
            patch(
                "magnet_provider.provider_process.run_one",
                side_effect=recovering_run,
            ),
            patch(
                "magnet_provider.provider_process._publish_status",
                side_effect=publish,
            ),
        ):
            with self.assertRaises(_StatusPublishError):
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
                "magnet_provider.provider_process.run_one",
                side_effect=cancelled_run,
            ),
            patch(
                "magnet_provider.provider_process._publish_status",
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
            ["unready:server_a", "unready:runner", "ready"],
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

    async def test_ready_requires_runner_and_protocol_valid_feed(self) -> None:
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
            "magnet_provider.provider_process._publish_status",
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
            ["unready:runner", "unready:server_a", "ready"],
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
            "magnet_provider.provider_process._run_selected_job", selected
        ), patch("magnet_provider.provider_process._publish_status"):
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
                "magnet_provider.provider_process.run_one",
                scripted_run,
            ):
                exit_code = await _admit_serially(
                    **_admission_arguments(provider, stop, status, pace)
                )
        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.views, [True, False])
        self.assertEqual(scripted_run.await_count, 2)
        self.assertEqual(pace_calls, [5.0])

    async def test_runner_unavailability_waits_for_recovery_before_retry(self) -> None:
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
                _publish_status(path, value)

            with (
                patch(
                    "magnet_provider.provider_process.run_one",
                    AsyncMock(
                        side_effect=(
                            AnalysisProcessorUnavailable(),
                            StaleSelection(),
                        )
                    ),
                ) as scripted_run,
                patch(
                    "magnet_provider.provider_process._publish_status",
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
                        "provider_event": "runner_unavailable",
                        "implementation.identity.implementation_ref": (
                            _ADMISSION_IDENTITY.implementation_ref
                        ),
                        "implementation.identity.analysis_kind_ref": (
                            _ADMISSION_IDENTITY.analysis_kind_ref
                        ),
                        "implementation.identity.runner_ref": (
                            _ADMISSION_IDENTITY.runner_ref
                        ),
                    },
                )
            ],
        )
        self.assertEqual(
            statuses,
            ["unready:server_a", "ready", "unready:runner", "ready"],
        )

    async def test_stop_during_runner_recovery_does_not_republish_ready(self) -> None:
        stop = asyncio.Event()

        class StopDuringReadiness:
            analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

            async def ensure_ready(self) -> bool:
                stop.set()
                return True

        async def pace(_stop: asyncio.Event | None, _interval: float) -> bool:
            return False

        statuses: list[str] = []
        with (
            patch(
                "magnet_provider.provider_process.run_one",
                new=AsyncMock(
                    return_value=AnalysisProcessorUnavailable()
                ),
            ),
            patch(
                "magnet_provider.provider_process._publish_status",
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
        self.assertEqual(statuses, ["unready:runner"])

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

        class TerminalRecoveryProcessor:
            analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

            def __init__(self) -> None:
                self.readiness_checks = 0

            async def ensure_ready(self) -> bool:
                self.readiness_checks += 1
                if self.readiness_checks == 2:
                    test_case.assertEqual(statuses[-1], "unready:runner")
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
                    "magnet_provider.provider_process.run_one",
                    scripted_run,
                ),
                patch(
                    "magnet_provider.provider_process._publish_status",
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
                "unready:runner",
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
            "magnet_provider.provider_process._publish_status",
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
                "magnet_provider.provider_process.run_one",
                AsyncMock(
                    return_value=SelectionNotAdmitted()
                ),
            ) as run_one,
            patch(
                "magnet_provider.provider_process._publish_status",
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
                raise _StatusPublishError()

        with (
            self.assertLogs(
                "magnet_provider",
                level="INFO",
            ) as logs,
            patch(
                "magnet_provider.provider_process.run_one",
                AsyncMock(
                    return_value=SelectionNotAdmitted()
                ),
            ),
            patch(
                "magnet_provider.provider_process._publish_status",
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
                        "magnet_provider.provider_process.run_one",
                        run_one,
                    ),
                    patch(
                        "magnet_provider.provider_process._publish_status",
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
                self.assertNotIn("runner_ref=", logs.records[0].getMessage())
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
                "magnet_provider.provider_process.run_one",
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
            "magnet_provider.provider_process.run_one",
            new=AsyncMock(return_value=InputReadUnavailable()),
        ), patch(
            "magnet_provider.provider_process._publish_status",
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
            "magnet_provider.provider_process.run_one",
            side_effect=run_one_with_redelivery,
        ), patch(
            "magnet_provider.provider_process._publish_status",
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
            ["unready:terminal_redelivery", "unready:runner", "ready"],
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
            "magnet_provider.provider_process.run_one",
            side_effect=run_one_during_stop,
        ), patch("magnet_provider.provider_process._publish_status"):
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
            "magnet_provider.provider_process.run_one",
            side_effect=run_one_after_failed_status,
        ), patch(
            "magnet_provider.provider_process._publish_status",
            side_effect=_StatusPublishError(),
        ), self.assertLogs("magnet_provider", logging.INFO) as logs:
            with self.assertRaises(_StatusPublishError):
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
                    "magnet_provider.provider_process._publish_status",
                    wraps=_publish_status,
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
            "magnet_provider.provider_process._publish_status",
            side_effect=_StatusPublishError(),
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
        first_policy = replace(
            ProviderEventLogging.load(),
            job_feed_unavailable=first_outage,
            job_feed_invalid=first_invalid,
        )
        second_policy = replace(
            ProviderEventLogging.load(),
            job_feed_unavailable=second_outage,
            job_feed_invalid=second_invalid,
        )
        provider = _FeedClient((JobFeedUnavailable(), object()))

        with patch(
            "magnet_provider.provider_process.ProviderEventLogging.load",
            side_effect=(first_policy, second_policy),
        ), patch("magnet_provider.provider_process._publish_status"):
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
                raise _StatusPublishError()

        with self.assertLogs("magnet_provider", logging.INFO) as logs, patch(
            "magnet_provider.provider_process._publish_status",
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
            "magnet_provider.provider_process._publish_status"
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


class ProviderProcessOwnershipTests(unittest.IsolatedAsyncioTestCase):
    def test_hello_preparation_reloads_descriptions_in_product_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = (root / "first.md", root / "second.md")
            for path, text in zip(paths, ("first old", "second old"), strict=True):
                path.write_text(text, encoding="utf-8")
            product = _product_with_hello_descriptions(paths)
            first = _prepare_product_hello(
                product,
                _shared_policy(drain_timeout=330),
                _signing_credential().provider_ref,
            )
            for path, text in zip(paths, ("first new", "second new"), strict=True):
                path.write_text(text, encoding="utf-8")
            second = _prepare_product_hello(
                product,
                _shared_policy(drain_timeout=330),
                _signing_credential().provider_ref,
            )

        self.assertEqual(
            [_hello_descriptions(first), _hello_descriptions(second)],
            [["first old", "second old"], ["first new", "second new"]],
        )

    async def test_hello_unavailability_repeats_at_configured_cadence(self) -> None:
        accepted_at = datetime(2026, 7, 29, tzinfo=UTC)
        client = Mock()
        client.publish_hello = AsyncMock(
            side_effect=(ProviderHelloUnavailable(), accepted_at)
        )
        pace = AsyncMock(side_effect=(False, True))
        stop = asyncio.Event()
        with patch(
            "magnet_provider.provider_process._prepare_product_hello",
            return_value=sentinel.command,
        ):
            with self.assertLogs("magnet_provider", logging.INFO) as logs:
                result = await _publish_provider_hello(
                    pace,
                    product=_product(),
                    policy=_shared_policy(drain_timeout=330),
                    provider_ref=_signing_credential().provider_ref,
                    provider_client=client,
                    stop_event=stop,
                )

        self.assertEqual(result, 0)
        self.assertEqual(client.publish_hello.await_count, 2)
        self.assertEqual(pace.await_args_list, [call(stop, 60.0), call(stop, 60.0)])
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                ("INFO", {"provider_event": "provider_hello_unavailable"}),
                (
                    "INFO",
                    {
                        "provider_event": "provider_hello_published",
                        "accepted_at": "2026-07-29T00:00:00Z",
                    },
                ),
            ],
        )

    async def test_lane_executor_runs_recovery_activation_and_service_in_order(self) -> None:
        events: list[str] = []
        arguments = _lane_executor_arguments()
        activate = Mock(
            side_effect=lambda *_arguments: events.append("bind") or sentinel.lane
        )
        recovery = AsyncMock(side_effect=lambda **_kwargs: events.append("recover"))
        admit = AsyncMock(side_effect=lambda **_kwargs: events.append("admit") or 7)

        with (
            patch("magnet_provider.provider_process._recover_terminal_intent", recovery),
            patch(
                "magnet_provider.provider_process._activate_analysis_lane",
                activate,
            ),
            patch("magnet_provider.provider_process._admit_serially", admit),
        ):
            result = await _run_analysis_lane(**arguments)

        self.assertEqual(result, 7)
        self.assertEqual(events, ["recover", "bind", "admit"])

    async def test_lane_executor_recovery_exit_does_not_construct_owner(self) -> None:
        for recovery_exit in (0, 1):
            with self.subTest(recovery_exit=recovery_exit):
                resources = _lane_executor_resources()
                recovery = AsyncMock(return_value=recovery_exit)
                with (
                    patch(
                        "magnet_provider.provider_process._recover_terminal_intent",
                        recovery,
                    ),
                    patch(
                        "magnet_provider.provider_process._activate_analysis_lane"
                    ) as activate,
                    patch("magnet_provider.provider_process._admit_serially") as admit,
                ):
                    result = await _run_analysis_lane(
                        **_lane_executor_arguments(resources=resources),
                    )

                self.assertEqual(result, recovery_exit)
                activate.assert_not_called()
                admit.assert_not_called()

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
                "magnet_provider.provider_process._recover_terminal_intent",
                side_effect=stop_after_recovery,
            ),
            patch(
                "magnet_provider.provider_process._activate_analysis_lane"
            ) as activate,
            patch("magnet_provider.provider_process._admit_serially") as admit,
        ):
            result = await _run_analysis_lane(**arguments)

        self.assertEqual(result, 0)
        activate.assert_not_called()
        admit.assert_not_called()

    async def test_process_operations_starts_and_joins_every_operation(self) -> None:
        stop = asyncio.Event()
        all_started = asyncio.Event()
        started: set[str] = set()
        joined: list[str] = []

        def operation(key: str):
            async def run(_pace: object) -> int:
                started.add(key)
                if len(started) == 2:
                    all_started.set()
                await stop.wait()
                joined.append(key)
                return 0

            return run

        operations = tuple(
            (key, operation(key)) for key in ("fixture_one", "fixture_two")
        )
        collection = asyncio.create_task(
            _run_process_operations(
                AsyncMock(),
                operations=operations,
                stop_event=stop,
            )
        )
        try:
            await asyncio.wait_for(all_started.wait(), timeout=1)
            active_names = {task.get_name() for task in asyncio.all_tasks()}
            self.assertTrue(
                {"provider-operation:fixture_one", "provider-operation:fixture_two"}
                <= active_names
            )
        finally:
            stop.set()
            result = await _join_test_task(collection)

        self.assertEqual(result, 0)
        self.assertEqual(set(joined), {"fixture_one", "fixture_two"})
        remaining_names = {task.get_name() for task in asyncio.all_tasks()}
        self.assertFalse(any(name.startswith("provider-operation:") for name in remaining_names))

    async def test_process_operations_rejects_early_exit_after_joining_sibling(
        self,
    ) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()
        emergency_release = asyncio.Event()

        async def block(_pace: object) -> int:
            sibling_started.set()
            try:
                await emergency_release.wait()
            finally:
                sibling_joined.set()
            return 0

        async def exit_early(_pace: object) -> int:
            await sibling_started.wait()
            return 0

        collection = asyncio.create_task(
            _run_process_operations(
                AsyncMock(),
                operations=(("blocking", block), ("early", exit_early)),
                stop_event=asyncio.Event(),
            )
        )
        try:
            with self.assertRaises(_OperationExitedEarly):
                await _join_test_task(collection)
        finally:
            emergency_release.set()
            if not collection.done():
                await _join_test_task(collection)

        self.assertTrue(sibling_joined.is_set())

    async def test_process_operations_classifies_self_cancellation(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()
        emergency_release = asyncio.Event()

        async def block(_pace: object) -> int:
            sibling_started.set()
            try:
                await emergency_release.wait()
            finally:
                sibling_joined.set()
            return 0

        async def cancel_self(_pace: object) -> int:
            await sibling_started.wait()
            task = asyncio.current_task()
            if task is None:
                raise AssertionError("lane operation must have an owned task")
            task.cancel()
            await asyncio.sleep(0)
            raise AssertionError("self-cancelled lane resumed")

        collection = asyncio.create_task(
            _run_process_operations(
                AsyncMock(),
                operations=(("blocking", block), ("cancelled", cancel_self)),
                stop_event=asyncio.Event(),
            )
        )
        try:
            with self.assertRaises(asyncio.CancelledError):
                await _join_test_task(collection)
        finally:
            emergency_release.set()
            if not collection.done():
                await _join_test_task(collection)

        self.assertTrue(sibling_joined.is_set())

    async def test_process_operations_joins_sibling_after_raw_failure(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()
        emergency_release = asyncio.Event()
        failure = RuntimeError("private lane failure")

        async def fail(_pace: _TestPace) -> int:
            await sibling_started.wait()
            raise failure

        with self.assertRaises(RuntimeError) as raised:
            await _run_with_blocked_sibling(
                fail,
                sibling_started,
                sibling_joined,
                emergency_release,
            )

        self.assertIs(raised.exception, failure)
        self.assertTrue(sibling_joined.is_set())

    async def test_process_operations_joins_sibling_after_nonzero_result(self) -> None:
        sibling_started = asyncio.Event()
        sibling_joined = asyncio.Event()
        emergency_release = asyncio.Event()

        async def return_nonzero(_pace: _TestPace) -> int:
            await sibling_started.wait()
            return 1

        result = await _run_with_blocked_sibling(
            return_nonzero,
            sibling_started,
            sibling_joined,
            emergency_release,
        )

        self.assertEqual(result, 1)
        self.assertTrue(sibling_joined.is_set())

    async def test_activation_failure_closes_published_owner_before_serving(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        admit = AsyncMock()
        spec = _configured_lane_with_runtime_events(
            runtime,
            events,
            processor=_TrackingProcessor("other_analysis", ready=True),
        )
        with self.assertRaises(_InvalidAnalysisRuntimeOwnerStartupError) as raised:
            await _run_with_implementation(spec, admit, events)

        self.assertIs(
            raised.exception.identity,
            spec.implementation.identity,
        )
        self.assertEqual(raised.exception.detail, "invalid_runtime_owner")
        runtime.aclose.assert_awaited_once_with()
        admit.assert_not_awaited()
        self.assertIn(
            "terminal_path:/var/lib/magnet-provider/terminal-intent.fixture.v1.json",
            events,
        )
        self.assertLess(events.index("terminal_recovery"), events.index("construct"))
        self.assertLess(events.index("construct"), events.index("activate"))

    def test_owner_is_published_before_activation_callback_starts(self) -> None:
        runtime = _ready_runtime()
        configured = _v1_2_spec()
        resources = _AnalysisLaneResources(
            configured=configured,
            terminal_intents=Mock(),
        )
        processor = _TrackingProcessor(
            configured.implementation.identity.analysis_kind_ref,
            ready=True,
        )

        def activate_callback(owner: AnalysisRuntimeOwner) -> object:
            self.assertIs(owner, runtime)
            self.assertIs(resources.runtime_owner, runtime)
            return processor

        activate = Mock(side_effect=activate_callback)
        prepared = _prepared_activation(runtime, activate)
        with patch(
            "magnet_provider.provider_process._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ):
            lane = _activate_analysis_lane(resources, _signing_credential())

        self.assertIs(lane.runtime_owner, runtime)
        self.assertIs(resources.runtime_owner, runtime)
        self.assertIs(lane.processor, processor)
        activate.assert_called_once_with(runtime)

    def test_activation_failure_leaves_owner_published_for_cleanup(self) -> None:
        runtime = _ready_runtime()
        configured = _v1_2_spec()
        resources = _AnalysisLaneResources(
            configured=configured,
            terminal_intents=Mock(),
        )
        failure = RuntimeError("private activation defect")
        prepared = _prepared_activation(
            runtime,
            Mock(side_effect=failure),
        )

        with patch(
            "magnet_provider.provider_process._prepare_lane_activation",
            return_value=(prepared, _fixture_authority(configured.implementation)),
        ), self.assertLogs("magnet_provider", level="ERROR"), self.assertRaises(
            RuntimeError
        ) as raised:
            _activate_analysis_lane(resources, _signing_credential())

        self.assertIs(raised.exception, failure)
        self.assertIs(resources.runtime_owner, runtime)

    async def test_invalid_cleanup_port_prevents_resource_preparation(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        runtime.aclose = None
        prepare = Mock()
        spec = _configured_lane_with_activation(runtime, prepare)
        admit = AsyncMock()

        with self.assertRaises(_InvalidAnalysisRuntimeOwnerStartupError) as raised:
            await _run_with_implementation(spec, admit, events)

        self.assertIs(
            raised.exception.identity,
            spec.implementation.identity,
        )
        self.assertEqual(raised.exception.detail, "invalid_runtime_owner")
        prepare.assert_not_called()
        admit.assert_not_awaited()

    async def test_construct_failure_claims_no_runtime_owner(self) -> None:
        runtime = _ready_runtime()
        failure = RuntimeError("private constructor defect")
        spec = _configured_lane_with_activation(
            runtime,
            Mock(),
            construct_owner=Mock(side_effect=failure),
        )
        with self.assertLogs(
            "magnet_provider", level="ERROR"
        ) as logs, self.assertRaises(RuntimeError) as raised:
            await _run_with_implementation(spec, AsyncMock(), [])

        self.assertIs(raised.exception, failure)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "ERROR",
                    {
                        "provider_event": (
                            "analysis_implementation_activation_failed"
                        ),
                        "identity.implementation_ref": "fixture",
                        "identity.analysis_kind_ref": "fixture_analysis",
                        "reason": "runtime_construction_failed",
                    },
                )
            ],
        )
        self.assertNotIn("private constructor defect", logs.records[0].getMessage())
        runtime.aclose.assert_not_awaited()

    async def test_activation_failure_closes_constructed_owner(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        private = ValueError("/private/path?api_key=secret\nforged")
        prepare = Mock(side_effect=private)
        spec = _configured_lane_with_activation(runtime, prepare)
        admit = AsyncMock()

        with self.assertLogs(
            "magnet_provider", level="ERROR"
        ) as logs, self.assertRaises(ValueError) as raised:
            await _run_with_implementation(spec, admit, events)

        self.assertIs(raised.exception, private)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "ERROR",
                    {
                        "provider_event": (
                            "analysis_implementation_activation_failed"
                        ),
                        "identity.implementation_ref": "fixture",
                        "identity.analysis_kind_ref": "fixture_analysis",
                        "reason": "resource_preparation_failed",
                    },
                )
            ],
        )
        message = logs.records[0].getMessage()
        self.assertNotIn("/private/path", message)
        self.assertNotIn("api_key", message)
        runtime.aclose.assert_awaited_once_with()
        admit.assert_not_awaited()
        prepare.assert_called_once_with(runtime)

    async def test_injected_product_preserves_complete_runtime_order(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        spec = _configured_lane_with_runtime_events(runtime, events)

        async def admit_lane(**arguments: object) -> int:
            events.append("admit")
            arguments["status_board"].stop_event.set()
            return 0

        admit = AsyncMock(side_effect=admit_lane)

        exit_code = await _run_with_implementation(spec, admit, events)

        self.assertEqual(exit_code, 0)
        arguments = admit.call_args.kwargs
        lane = arguments["lane"]
        self.assertIs(lane.configured.policy, spec.policy)
        self.assertIs(lane.runtime_owner, runtime)
        self.assertIs(
            lane.identity,
            spec.implementation.identity,
        )
        self.assertEqual(
            [event for event in events if event in _RUNTIME_ORDER_EVENTS],
            list(_RUNTIME_ORDER_EVENTS),
        )
        runtime.aclose.assert_awaited_once_with()

    async def test_terminal_recovery_exit_does_not_construct_owner(self) -> None:
        events: list[str] = []
        spec = _v1_2_spec()
        product = _product(E01_IMPLEMENTATION)
        admit = AsyncMock()
        recovery = AsyncMock(return_value=1)
        loop = asyncio.get_running_loop()

        with (
            _startup_patches(events, spec),
            _implementation_process_patches(admit, events, E01_IMPLEMENTATION),
            patch(
                "magnet_provider.provider_process._recover_terminal_intent",
                recovery,
            ),
            patch(
                "magnet_provider.analysis_implementation.read_bounded_regular_file"
            ) as read_binding_document,
            patch.object(loop, "add_signal_handler"),
            patch.object(loop, "remove_signal_handler"),
        ):
            result = await _run_provider(
                product, Path("/unused"), maximum_shutdown_drain_seconds=330
            )

        self.assertEqual(result, 1)
        recovery.assert_awaited_once()
        admit.assert_not_awaited()
        self.assertNotIn("authority", events)
        read_binding_document.assert_not_called()

    async def test_runtime_opens_every_store_before_starting_lanes(self) -> None:
        product = _multi_implementation_product()
        probe = _MultiLaneAssemblyProbe(product)
        result = await _run_multi_lane_provider(
            product,
            probe.plan,
            probe.open_store,
            probe.run_operations,
        )
        self.assertEqual(result, 0)
        probe.assert_evidence(self)

    async def test_nth_store_failure_closes_earlier_stores_before_lane_start(
        self,
    ) -> None:
        product = _multi_implementation_product()
        error, failure, run_operations, events = (
            await _second_store_failure_evidence(product)
        )
        self.assertIs(error, failure)
        run_operations.assert_not_awaited()
        self.assertEqual(events, ["terminal_close"])

    def test_unexpected_store_close_failure_does_not_strand_earlier_store(
        self,
    ) -> None:
        events, stores, second = _unexpected_store_close_fixture()
        failures: set[tuple[str | None, str | None, str]] = set()
        event_logging = ProviderEventLogging.load()
        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            _close_terminal_intent_stores(
                stores,
                event_logging=event_logging,
                failures=failures,
            )
        self.assertEqual(events, ["second_close", "first_close"])
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(
            _logged_event(logs.records[0]),
            (
                "WARNING",
                {
                    "provider_event": "cleanup_failed",
                    "operation": "terminal_intent_store_close",
                    **_cleanup_facts(second, "terminal_intent_store"),
                },
            ),
        )

    async def test_activation_failure_stops_and_joins_live_sibling(self) -> None:
        probe = _MultiLaneActivationFailureProbe()
        with self.assertRaises(RuntimeError) as raised:
            await probe.run()
        self.assertIs(raised.exception, probe.failure)
        probe.assert_evidence(self)

    async def test_preflight_prepares_every_implementation_in_order(self) -> None:
        product = _multi_implementation_product()
        lanes = tuple(
            ConfiguredAnalysisLane(item, _lane_policy())
            for item in product.implementations
        )
        plan = ConfiguredProvider(
            "fixture.config.v1",
            _shared_policy(drain_timeout=330),
            lanes,
        )
        credential = _signing_credential()
        prepare = Mock()

        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(plan, credential),
        ), patch(
            "magnet_provider.provider_process._load_server_tls_trust"
        ), patch(
            "magnet_provider.provider_process._prepare_provider_http_profile"
        ), patch(
            "magnet_provider.provider_process._prepare_product_hello"
        ), patch(
            "magnet_provider.provider_process._prepare_lane_activation",
            prepare,
        ):
            result = await _validate_startup(
                product,
                Path("/unused"),
                maximum_shutdown_drain_seconds=330,
            )

        self.assertEqual(result, 0)
        self.assertEqual(
            prepare.call_args_list,
            [call(lane, credential) for lane in lanes],
        )

    async def test_httpx_close_failure_still_blocks_later_sends(self) -> None:
        transport = _CloseFailingTransport()
        client = httpx.AsyncClient(transport=transport)

        with self.assertRaisesRegex(RuntimeError, "private transport close failure"):
            await client.aclose()

        self.assertTrue(client.is_closed)
        with self.assertRaises(RuntimeError):
            await client.get("https://server-a.invalid/")
        self.assertEqual(transport.requests, 0)

    async def test_provider_cutoff_interrupts_every_runtime_before_lane_join(
        self,
    ) -> None:
        probe = _MultiLaneCutoffProbe()
        result = await probe.run()
        self.assertEqual(result, 1)
        probe.assert_evidence(self)

    async def test_partial_signal_registration_is_unwound(self) -> None:
        primary = RuntimeError("private signal registration failure")
        events: list[str] = []
        server = _TrackedCloseOwner("server", events=events)
        interpreter = _TrackedCloseOwner("interpreter", events=events)
        loop = asyncio.get_running_loop()

        def remove_handler(_handled_signal: signal.Signals) -> bool:
            events.append("signal_remove")
            return True

        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(
                _process_plan(drain_timeout=330),
                _signing_credential(),
            ),
        ), patch(
            "magnet_provider.provider_process.FileTerminalIntentStore",
            return_value=_NoTerminalIntents(),
        ), patch(
            "magnet_provider.provider_process._open_server_http_client",
            return_value=server,
        ), patch(
            "magnet_provider.provider_process.httpx.AsyncClient",
            return_value=interpreter,
        ), patch.object(
            loop,
            "add_signal_handler",
            side_effect=(None, primary),
        ), patch.object(
            loop,
            "remove_signal_handler",
            side_effect=remove_handler,
        ) as remove_signal, patch(
            "magnet_provider.provider_process.ProviderHttpClient"
        ) as construct:
            with self.assertRaises(RuntimeError) as raised:
                await _run_provider(
                    _product(),
                    Path("/unused"),
                    maximum_shutdown_drain_seconds=330,
                )

        self.assertIs(raised.exception, primary)
        remove_signal.assert_called_once_with(signal.SIGINT)
        construct.assert_not_called()
        self.assertTrue(server.closed)
        self.assertFalse(interpreter.closed)
        self.assertLess(events.index("server_close"), events.index("signal_remove"))

    async def test_run_provider_joins_adapters_and_preserves_primary_failure(
        self,
    ) -> None:
        events: list[str] = []
        server = _TrackedCloseOwner("server", events=events, fail=True)
        interpreter = _TrackedCloseOwner("interpreter", events=events)
        runner = _TrackedCloseOwner("runner", events=events)
        endpoints = _TrackedEndpointOwner(events, fail=True)
        provider = _TrackedProviderClient(events, fail=True)
        primary = RuntimeError("private runtime failure")
        authority = _authority()
        loop = asyncio.get_running_loop()
        processor = _ReadyProcessor()
        runtime = Mock()

        def activate_runtime(**arguments: object) -> object:
            events.append("runtime_activate")
            bind = arguments["bind_interpreter_endpoints"]
            if not callable(bind):
                raise AssertionError("runtime endpoint binder must be callable")
            self.assertIs(bind(http_client=interpreter), endpoints)
            return processor

        runtime.activate.side_effect = activate_runtime

        async def close_runtime() -> None:
            try:
                await endpoints.join_response_releases()
            except RuntimeError:
                pass
            await interpreter.aclose()
            await runner.aclose()
            raise AnalysisRuntimeCleanupError(
                ("interpreter_response_release_join",)
            )

        runtime.aclose = AsyncMock(side_effect=close_runtime)
        plan = PRODUCT.configure(_CONFIG.encode("utf-8"))

        class FailingTerminalStore(_NoTerminalIntents):
            def close(self) -> None:
                events.append("terminal_close")
                raise TerminalIntentUnavailable(operation="close", reason="filesystem_unavailable")

        def remove_handler(handled_signal: signal.Signals) -> bool:
            events.append(f"signal_remove:{handled_signal.name}")
            return True

        def load_policy(*_arguments: object) -> AnalysisFailurePolicy:
            events.append("failure_policy")
            return authority.failure_policy

        def prepare_endpoint_specs() -> tuple[object, ...]:
            events.append("endpoint_specs")
            return (sentinel.endpoint_spec,)

        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(
                plan,
                _signing_credential(),
            ),
        ), patch(
            "magnet_provider.provider_process._load_failure_policy",
            side_effect=load_policy,
        ), patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=_E01_BINDING_CONFIG.encode("utf-8"),
        ), patch(
            "magnet_provider.provider_process._construct_run_authority",
            return_value=authority,
        ), patch(
            "magnet_provider.provider_process.FileTerminalIntentStore",
            return_value=FailingTerminalStore(events),
        ) as construct_terminal_store, patch(
            "magnet_provider.provider_process._open_server_http_client",
            return_value=server,
        ), patch(
            "magnet_provider.provider_process.ProviderHttpClient",
            return_value=provider,
        ), patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.binding._endpoint_specs",
            side_effect=prepare_endpoint_specs,
        ) as prepare_endpoints, patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.binding.bind_openai_chat_endpoints",
            autospec=True,
            return_value=endpoints,
        ) as bind_endpoints, patch(
            "magnet_provider_bindings.e_01_jvae_nmrexp.binding.E01Runtime",
            return_value=runtime,
        ), patch(
            "magnet_provider.provider_process._admit_serially",
            new_callable=AsyncMock,
            side_effect=primary,
        ) as admit, patch.object(
            loop,
            "add_signal_handler",
        ), patch.object(
            loop,
            "remove_signal_handler",
            side_effect=remove_handler,
        ), self.assertLogs(
            "magnet_provider", logging.INFO
        ) as cleanup_logs:
            with self.assertRaises(RuntimeError) as raised:
                await _run_provider(
                    PRODUCT,
                    Path("/unused"),
                    maximum_shutdown_drain_seconds=330,
                )

        self.assertIs(raised.exception, primary)
        construct_terminal_store.assert_called_once_with(
            Path("/var/lib/magnet-provider/terminal-intent.v1.json"),
            server_a_origin="https://api.example.test",
            provider_ref="provider:nmr-core",
        )
        prepare_endpoints.assert_called_once_with()
        endpoint_specs, call_policy = bind_endpoints.call_args.args
        self.assertEqual(endpoint_specs, (sentinel.endpoint_spec,))
        self.assertEqual(call_policy.request_timeout_seconds, 25.0)
        self.assertEqual(call_policy.turn_timeout_seconds, 60.0)
        self.assertIs(bind_endpoints.call_args.kwargs["http_client"], interpreter)
        lane = admit.call_args.kwargs["lane"]
        self.assertIs(lane.authority, authority)
        self.assertIs(lane.runtime_owner, runtime)
        self.assertIs(lane.processor, processor)
        self.assertIs(lane.identity, E01_IMPLEMENTATION.identity)
        self.assertNotIn("analysis_runtime", admit.call_args.kwargs)
        self.assertNotIn("analysis_processor", admit.call_args.kwargs)
        runtime.aclose.assert_awaited_once_with()
        self.assertLess(
            events.index("terminal_load"), events.index("failure_policy")
        )
        self.assertLess(
            events.index("failure_policy"), events.index("endpoint_specs")
        )
        self.assertLess(
            events.index("endpoint_specs"), events.index("runtime_activate")
        )
        self.assertLess(events.index("endpoint_join"), events.index("interpreter_close"))
        first_signal_removal = next(
            index
            for index, value in enumerate(events)
            if value.startswith("signal_remove:")
        )
        for cleanup in (
            "endpoint_join",
            "server_close",
            "interpreter_close",
            "runner_close",
            "provider_join",
            "terminal_close",
        ):
            self.assertLess(events.index(cleanup), first_signal_removal)
        logged_events = [_logged_event(record) for record in cleanup_logs.records]
        self.assertEqual(
            [
                event
                for event in logged_events
                if event[1].get("provider_event")
                in {"provider_operations_failed", "status_publish_failed"}
            ],
            [
                ("INFO", {"provider_event": "provider_operations_failed"}),
                ("INFO", {"provider_event": "status_publish_failed"}),
            ],
        )
        self.assertCountEqual(
            [
                event
                for event in logged_events
                if event[1].get("provider_event") == "cleanup_failed"
            ],
            [
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "server_http_close",
                    },
                ),
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "interpreter_response_release_join",
                        **_cleanup_facts(E01_IMPLEMENTATION.identity),
                    },
                ),
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "provider_response_cleanup_join",
                    },
                ),
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "terminal_intent_store_close",
                        "reason": "filesystem_unavailable",
                        **_cleanup_facts(
                            E01_IMPLEMENTATION.identity,
                            "terminal_intent_store",
                        ),
                    },
                ),
            ],
        )

    async def test_recovery_completes_before_analysis_authority_failure(
        self,
    ) -> None:
        events: list[str] = []
        server = _TrackedCloseOwner("server", events=events)
        command = prepare_attempt_fail(
            execution_attempt_ref="execution_attempt:sha256:" + "b" * 64,
            failure_code="model_output_invalid",
            failure_message="Retained terminal command.",
        )
        retained = TerminalIntent(
            server_a_origin="https://api.example.test",
            provider_ref="provider:nmr-core",
            provider_attempt_key="magnet-provider.v1:" + "a" * 64,
            job_ref="job:one",
            command=command,
        )

        class RetainedStore(_NoTerminalIntents):
            intent: TerminalIntent | None = retained
            clear_outcomes = iter(
                (
                    TerminalIntentUnavailable(operation="clear", reason="directory_sync_failed"),
                    TerminalIntentUnavailable(operation="clear", reason="filesystem_unavailable"),
                    None,
                )
            )
            clear_attempts = 0

            def load(self) -> TerminalIntent | None:
                events.append("terminal_load")
                return self.intent

            def clear(self, intent: TerminalIntent, /) -> None:
                if intent != retained:
                    raise AssertionError("recovery cleared a different intent")
                self.clear_attempts += 1
                outcome = next(self.clear_outcomes)
                if outcome is not None:
                    raise outcome
                events.append("terminal_clear")
                self.intent = None

        class Provider(_TrackedProviderClient):
            async def fail_attempt(self, attempted: object) -> bytes:
                if attempted != command:
                    raise AssertionError("recovery sent a different command")
                events.append("terminal_send")
                return canonical_json_bytes(
                    {
                        "committed_at": "2026-07-20T12:35:00Z",
                        "execution_attempt_ref": command.execution_attempt_ref,
                        "failure_code": command.failure_code,
                        "failure_message": command.failure_message,
                        "replayed": True,
                        "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
                    }
                )

        provider = Provider(events)
        terminal_intents = RetainedStore(events)
        implementation = _unopened_implementation()
        preparer = Mock()
        spec = _lane_spec(implementation, _lane_policy(), preparer)

        def load_failure_policy(*_args: object) -> object:
            events.append("failure_policy_load")
            raise _StartupValidationError(
                stage="analysis_failure_policy",
                detail="analysis failure policy is not valid TOML",
            )

        event_logging = replace(
            ProviderEventLogging.load(),
            terminal_intent_store_unavailable=(
                lambda _message: events.append("terminal_store_unavailable")
            ),
            terminal_intent_recovered=(
                lambda _message: events.append("terminal_intent_recovered")
            ),
            terminal_intent_retired=(
                lambda _message: events.append("terminal_intent_retired")
            ),
        )
        pace = AsyncMock(return_value=False)
        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(
                _process_plan(drain_timeout=330, spec=spec),
                _signing_credential(),
            ),
        ), patch(
            "magnet_provider.provider_process._load_failure_policy",
            side_effect=load_failure_policy,
        ), patch(
            "magnet_provider.provider_process.FileTerminalIntentStore",
            return_value=terminal_intents,
        ), patch(
            "magnet_provider.provider_process._open_server_http_client",
            return_value=server,
        ), patch(
            "magnet_provider.provider_process.httpx.AsyncClient",
        ) as construct_interpreter_http, patch(
            "magnet_provider.provider_process.ProviderHttpClient",
            return_value=provider,
        ), patch.object(
            asyncio.get_running_loop(),
            "add_signal_handler",
        ), patch.object(
            asyncio.get_running_loop(),
            "remove_signal_handler",
        ), patch.object(
            ProviderEventLogging,
            "load",
            return_value=event_logging,
        ), patch(
            "magnet_provider.provider_process._publish_status",
        ) as publish, patch(
            "magnet_provider.provider_process._paced_wait",
            new=pace,
        ):
            with self.assertRaises(_StartupValidationError) as raised:
                await _run_provider(
                    _product(implementation),
                    Path("/unused"),
                    maximum_shutdown_drain_seconds=330,
                )

        self.assertEqual(raised.exception.stage, "analysis_failure_policy")
        self.assertLess(events.index("terminal_load"), events.index("terminal_send"))
        self.assertLess(events.index("terminal_send"), events.index("terminal_clear"))
        self.assertLess(
            events.index("terminal_clear"),
            events.index("failure_policy_load"),
        )
        construct_interpreter_http.assert_not_called()
        preparer.assert_not_called()
        implementation.parse_failure_policy.assert_not_called()
        self.assertEqual(events.count("terminal_send"), 1)
        self.assertEqual(terminal_intents.clear_attempts, 3)
        self.assertEqual(pace.await_count, 2)
        self.assertEqual(publish.call_count, 2)
        self.assertEqual(
            publish.call_args_list[0].args[1],
            "unready:terminal_redelivery",
        )
        self.assertEqual(publish.call_args_list[1].args[1], "unready:fatal")
        expected_order = (
            "terminal_load",
            "terminal_intent_recovered",
            "terminal_send",
            "terminal_store_unavailable",
            "terminal_clear",
            "terminal_intent_retired",
            "failure_policy_load",
        )
        self.assertEqual(
            [event for event in events if event in expected_order],
            list(expected_order),
        )


class ProviderLaneIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_runner_unavailability_does_not_block_another_lane(
        self,
    ) -> None:
        product = _multi_implementation_product()
        first, second = (item for item in product.implementations)
        stop = asyncio.Event()
        forced_shutdown = asyncio.Event()
        runner_waiting = asyncio.Event()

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
            runner_waiting.set()
            await stop.wait()
            return True

        async def complete_selected_job(
            selected: SelectedJob, **arguments: object
        ) -> AttemptCompleteReceipt:
            self.assertIs(selected, selection)
            self.assertEqual(arguments["implementation_ref"], second.identity.implementation_ref)
            self.assertIs(arguments["analysis_processor"], available)
            await runner_waiting.wait()
            return _attempt_complete_receipt()

        with tempfile.TemporaryDirectory() as directory:
            status_board = _ProviderStatusBoard(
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
                "magnet_provider.provider_process.run_one",
                side_effect=complete_selected_job,
            ) as run_one_call:
                result = await _run_collection_until(
                    pace,
                    operations,
                    stop,
                    runner_waiting,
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
            status_board = _ProviderStatusBoard(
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
                "magnet_provider.provider_process.run_one",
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
            status_board = _ProviderStatusBoard(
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
            status_board = _ProviderStatusBoard(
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
                _publish_status(path, status)
                if status == "held:reconciliation":
                    hold_published.set()

            pace = AsyncMock(side_effect=AssertionError("pace was not expected"))
            with patch(
                "magnet_provider.provider_process.run_one",
                side_effect=reconcile,
            ) as run_one_call, patch(
                "magnet_provider.provider_process._publish_status",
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

        first_store, second_store = object(), object()
        first_resources = _AnalysisLaneResources(
            _lane_spec(first, _lane_policy(), Mock()), first_store
        )
        second_resources = _AnalysisLaneResources(
            _lane_spec(second, _lane_policy(), Mock()), second_store
        )
        second_lane = _running_lane_for_static_implementation(
            second,
            _TrackingProcessor(second.identity.analysis_kind_ref, ready=True),
        )
        provider_client = object()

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
            resources: _AnalysisLaneResources,
            status_board: _ProviderStatusBoard,
        ) -> tuple[str, _TestLaneOperation]:
            async def run(pace: _TestPace) -> int:
                return await _run_analysis_lane(
                    resources=resources,
                    credential=_signing_credential(),
                    provider_client=provider_client,
                    status_board=status_board,
                    pace=pace,
                    forced_shutdown=forced_shutdown,
                )

            return resources.identity.implementation_ref, run

        with tempfile.TemporaryDirectory() as directory:
            status_board = _ProviderStatusBoard(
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
                "magnet_provider.provider_process._recover_terminal_intent",
                side_effect=recover,
            ) as recovery_call, patch(
                "magnet_provider.provider_process._activate_analysis_lane",
                return_value=second_lane,
            ) as activate, patch(
                "magnet_provider.provider_process._admit_serially",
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
        activate.assert_called_once_with(second_resources, ANY)
        admit_call.assert_awaited_once()
        pace.assert_not_awaited()


class ProviderShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_join_re_raises_cancellation_only_after_child_exit(
        self,
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def cleanup() -> None:
            started.set()
            await release.wait()
            finished.set()

        child = asyncio.create_task(cleanup())
        await started.wait()
        current = asyncio.current_task()
        self.assertIsNotNone(current)
        asyncio.get_running_loop().call_soon(current.cancel)
        asyncio.get_running_loop().call_later(0.01, release.set)
        try:
            with self.assertRaises(asyncio.CancelledError):
                await _join_cleanup_task(child)
            await asyncio.sleep(0)
        finally:
            self.assertEqual(current.cancelling(), 1)
            self.assertEqual(current.uncancel(), 0)
        self.assertTrue(finished.is_set())
        self.assertTrue(child.done())
        self.assertFalse(child.cancelled())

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
            "magnet_provider.provider_process._publish_status"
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

    async def test_operation_timeout_is_not_reported_as_drain_expiry(self) -> None:
        stop = asyncio.Event()
        stop.set()

        async def fail(_pace: object) -> int:
            raise TimeoutError

        with tempfile.TemporaryDirectory() as directory, self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs:
            with self.assertRaises(TimeoutError):
                await _run_with_shutdown_drain(
                    fail,
                    pace=AsyncMock(),
                    task_name="timeout-proof",
                    status_board=_status_board(Path(directory) / "status", stop),
                    shutdown_drain_timeout=1,
                    force_close=AsyncMock(),
                )

        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "provider_operations_failed"})],
        )

    async def test_stopped_operation_failure_crosses_fatal_boundary(self) -> None:
        stop = asyncio.Event()
        stop.set()
        failure = RuntimeError("private stopped operation failure")

        async def fail(_pace: object) -> int:
            raise failure

        with tempfile.TemporaryDirectory() as directory, self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs:
            status_path = Path(directory) / "status"
            with self.assertRaises(RuntimeError) as raised:
                await _run_with_shutdown_drain(
                    fail,
                    pace=AsyncMock(),
                    task_name="stopped-failure-proof",
                    status_board=_status_board(status_path, stop),
                    shutdown_drain_timeout=1,
                    force_close=AsyncMock(),
                )
            status = status_path.read_bytes()

        self.assertIs(raised.exception, failure)
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "provider_operations_failed"})],
        )
        self.assertEqual(status, b"stopping\n")

    async def test_stopped_operation_cancellation_is_classified(self) -> None:
        stop = asyncio.Event()
        stop.set()

        async def cancel(_pace: object) -> int:
            raise asyncio.CancelledError

        with tempfile.TemporaryDirectory() as directory, self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs:
            with self.assertRaises(_ProcessOperationFailed):
                await _run_with_shutdown_drain(
                    cancel,
                    pace=AsyncMock(),
                    task_name="stopped-cancellation-proof",
                    status_board=_status_board(Path(directory) / "status", stop),
                    shutdown_drain_timeout=1,
                    force_close=AsyncMock(),
                )

        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "provider_operations_failed"})],
        )

    async def test_stop_during_waiter_join_still_publishes_stopping(self) -> None:
        stop = asyncio.Event()

        async def succeed(_pace: object) -> int:
            return 7

        async def join_with_signal(task: asyncio.Task[object]) -> None:
            if task.get_name() == "provider-stop":
                stop.set()
            await _join_task(task)

        with tempfile.TemporaryDirectory() as directory, patch(
            "magnet_provider.provider_process._join_task",
            side_effect=join_with_signal,
        ):
            status_path = Path(directory) / "status"
            result = await _run_with_shutdown_drain(
                succeed,
                pace=AsyncMock(),
                task_name="completion-race-proof",
                status_board=_status_board(status_path, stop),
                shutdown_drain_timeout=1,
                force_close=AsyncMock(),
            )
            status = status_path.read_bytes()

        self.assertEqual(result, 7)
        self.assertEqual(status, b"stopping\n")

    async def test_forced_recovery_defers_without_false_reconciliation(self) -> None:
        intent = _retained_failure_intent()

        class Provider:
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
            "magnet_provider.provider_process.deliver_retained_terminal_intent",
            new=AsyncMock(return_value=reconciliation),
        ), patch("magnet_provider.provider_process._hold", new=hold), patch(
            "magnet_provider.provider_process._publish_status"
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
            "magnet_provider.provider_process.run_one",
            side_effect=retention_cutoff,
        ), patch(
            "magnet_provider.provider_process._publish_status",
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
            "magnet_provider.provider_process.run_one",
            side_effect=retirement_cutoff,
        ), patch(
            "magnet_provider.provider_process._publish_status",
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
        event_logging = replace(
            ProviderEventLogging.load(),
            reconciliation_required=reconciliation_required,
        )
        with patch(
            "magnet_provider.provider_process.run_one",
            new_callable=AsyncMock,
            side_effect=FatalRunError(
                "provider_fail_delivery_exception",
                reconciliation=evidence,
            ),
        ), patch(
            "magnet_provider.provider_process.ProviderEventLogging.load",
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
            "magnet_provider.provider_process.run_one",
            new_callable=AsyncMock,
            side_effect=FatalRunError(
                "provider_fail_delivery_exception",
                reconciliation=evidence,
            ),
        ), patch(
            "magnet_provider.provider_process._publish_status",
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

    async def test_stopping_is_not_overwritten_by_draining_admission(self) -> None:
        analysis_started = asyncio.Event()
        release_admission = asyncio.Event()
        stopping_published = asyncio.Event()
        stop = asyncio.Event()
        selection = _selection("job:draining")
        provider = _FeedClient(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(selection,),
                    next_cursor=None,
                ),
            )
        )

        async def run_selected(*_args: object, **_kwargs: object) -> object:
            analysis_started.set()
            await release_admission.wait()
            return AnalysisProcessorUnavailable()

        with tempfile.TemporaryDirectory() as directory:
            status_path = Path(directory) / "status"
            real_publish = _publish_status

            def publish(path: Path, value: str) -> None:
                real_publish(path, value)
                if value == "stopping":
                    stopping_published.set()

            with patch(
                "magnet_provider.provider_process.run_one",
                side_effect=run_selected,
            ), patch(
                "magnet_provider.provider_process._publish_status",
                side_effect=publish,
            ):
                status_board = _status_board(status_path, stop)

                async def serve(operation_pace: object) -> int:
                    return await _admit_serially(
                        lane=_running_lane_for_processor(),
                        provider_client=provider,
                        terminal_intents=_NoTerminalIntents(),
                        status_board=status_board,
                        forced_shutdown=asyncio.Event(),
                        pace=operation_pace,
                    )

                serving = asyncio.create_task(
                    _run_with_shutdown_drain(
                        serve,
                        pace=AsyncMock(return_value=True),
                        task_name="draining-admission-proof",
                        status_board=status_board,
                        shutdown_drain_timeout=1,
                        force_close=AsyncMock(),
                    )
                )
                await analysis_started.wait()
                stop.set()
                await stopping_published.wait()
                release_admission.set()
                exit_code = await serving

            self.assertEqual(exit_code, 0)
            self.assertEqual(status_path.read_bytes(), b"stopping\n")

    async def test_forced_close_attempts_server_then_every_runtime(self) -> None:
        events: list[str] = []
        first_started = asyncio.Event()
        second_started = asyncio.Event()
        release_runtimes = asyncio.Event()
        server_http = _TrackedCloseOwner(
            "server", events=events, fail=True
        )
        first_runtime = _TrackedInterruptOwner(
            "first_runtime", events=events, fail=True,
            close_started=first_started,
            close_release=release_runtimes,
        )
        second_runtime = _TrackedInterruptOwner(
            "second_runtime", events=events, fail=True,
            close_started=second_started,
            close_release=release_runtimes,
        )
        cleanup_failures = set()
        owners = (
            (E01_IMPLEMENTATION.identity, first_runtime),
            (_FIXTURE_IDENTITY, second_runtime),
        )

        event_logging = ProviderEventLogging.load()
        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            closing = asyncio.create_task(
                _close_server_and_implementations(
                    server_http,
                    owners,
                    event_logging=event_logging,
                    failures=cleanup_failures,
                    interrupt_runtime=True,
                )
            )
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        first_started.wait(), second_started.wait()
                    ),
                    1,
                )
                self.assertTrue(server_http.closed)
            finally:
                release_runtimes.set()
                await closing

        self.assertTrue(first_runtime.closed)
        self.assertTrue(second_runtime.closed)
        self.assertEqual(events[0], "server_close")
        self.assertCountEqual(
            events[1:],
            (
                "first_runtime_interrupt",
                "first_runtime_close",
                "second_runtime_interrupt",
                "second_runtime_close",
            ),
        )
        self.assertCountEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "server_http_close",
                    },
                ),
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "analysis_runtime_close",
                        **_cleanup_facts(E01_IMPLEMENTATION.identity),
                    },
                ),
                (
                    "WARNING",
                    {
                        "provider_event": "cleanup_failed",
                        "operation": "analysis_runtime_close",
                        **_cleanup_facts(_FIXTURE_IDENTITY),
                    },
                ),
            ],
        )

    async def test_cutoff_joins_operation_after_forced_close(self) -> None:
        stop = asyncio.Event()
        stop.set()
        release = asyncio.Event()
        events: list[str] = []

        async def operation(pace: object) -> int:
            self.assertTrue(await pace(None, 1_000))
            events.append("cutoff_observed")
            await release.wait()
            events.append("operation_joined")
            return 0

        async def force_close() -> None:
            events.append("forced_close")
            release.set()

        async def wait_for_cutoff(
            interrupt: asyncio.Event | None, _interval: float
        ) -> bool:
            if interrupt is None:
                raise AssertionError("cutoff-aware pace requires an event")
            await interrupt.wait()
            return True

        with tempfile.TemporaryDirectory() as directory, self.assertLogs(
            "magnet_provider", logging.INFO
        ) as logs:
            with self.assertRaises(_ProcessOperationFailed):
                await _run_with_shutdown_drain(
                    operation,
                    pace=wait_for_cutoff,
                    task_name="cutoff-join-proof",
                    status_board=_status_board(Path(directory) / "status", stop),
                    shutdown_drain_timeout=0.001,
                    force_close=force_close,
                )

        self.assertEqual(
            events, ["forced_close", "cutoff_observed", "operation_joined"]
        )
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [("INFO", {"provider_event": "shutdown_forced"})],
        )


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


class _TrackedCloseOwner:
    def __init__(
        self,
        name: str,
        *,
        events: list[str] | None = None,
        closed_event: asyncio.Event | None = None,
        close_started: asyncio.Event | None = None,
        close_release: asyncio.Event | None = None,
        fail: bool = False,
    ) -> None:
        self._name = name
        self._events = events
        self._closed_event = closed_event
        self._close_started = close_started
        self._close_release = close_release
        self._fail = fail
        self.closed = False

    async def aclose(self) -> None:
        if self._close_started is not None:
            self._close_started.set()
        if self._close_release is not None:
            await self._close_release.wait()
        self.closed = True
        if self._events is not None:
            self._events.append(f"{self._name}_close")
        if self._closed_event is not None:
            self._closed_event.set()
        if self._fail:
            raise RuntimeError("private close failure")

    async def interrupt(self) -> None:
        await self.aclose()


class _TrackedInterruptOwner(_TrackedCloseOwner):
    async def interrupt(self) -> None:
        if self._events is not None:
            self._events.append(f"{self._name}_interrupt")
        await super().interrupt()


class _CutoffObservingServer(_TrackedCloseOwner):
    def __init__(
        self, events: list[str], forced_events: list[asyncio.Event]
    ) -> None:
        super().__init__("server", events=events)
        self._forced_events = forced_events

    async def aclose(self) -> None:
        if len(self._forced_events) != 2:
            raise AssertionError("every lane must receive the cutoff event")
        first, second = self._forced_events
        if first is not second or not first.is_set():
            raise AssertionError("cutoff must precede Server A closure")
        await super().aclose()


class _TrackedEndpointOwner:
    endpoints: tuple[object, ...] = ()

    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self._events = events
        self._fail = fail

    async def join_response_releases(self) -> None:
        self._events.append("endpoint_join")
        if self._fail:
            raise RuntimeError("private endpoint cleanup failure")


class _TrackedProviderClient:
    def __init__(
        self,
        events: list[str],
        *,
        hello_published: asyncio.Event | None = None,
        fail: bool = False,
    ) -> None:
        self._events = events
        self._hello_published = hello_published
        self._fail = fail
        self.origin = "https://api.example.test"

    async def publish_hello(self, _command: object) -> datetime:
        self._events.append("hello_publish")
        if self._hello_published is not None:
            self._hello_published.set()
        return datetime(2026, 7, 29, tzinfo=UTC)

    async def join_response_cleanup(self) -> None:
        self._events.append("provider_join")
        if self._fail:
            raise RuntimeError("private provider cleanup failure")


class _CloseFailingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        return httpx.Response(200, request=request)

    async def aclose(self) -> None:
        raise RuntimeError("private transport close failure")


class _ReadyProcessor:
    analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

    def __init__(self, readiness: tuple[bool, ...] = (True,)) -> None:
        self._readiness = iter(readiness)
        self.readiness_checks = 0

    async def ensure_ready(self) -> bool:
        self.readiness_checks += 1
        return next(self._readiness)


class _FixtureReadyProcessor(_ReadyProcessor):
    analysis_kind_ref = "fixture_analysis"


class _TrackingProcessor:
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
    status_board: _ProviderStatusBoard,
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
    status_board: _ProviderStatusBoard,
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
        _run_process_operations(pace, operations=operations, stop_event=stop)
    )
    try:
        for observation in observations:
            await asyncio.wait_for(observation.wait(), 1)
    finally:
        stop.set()
        await _join_test_task(collection)
    return collection.result()


async def _run_with_blocked_sibling(
    trigger: _TestLaneOperation,
    sibling_started: asyncio.Event,
    sibling_joined: asyncio.Event,
    emergency_release: asyncio.Event,
) -> int:
    block = _blocking_lane(
        sibling_started, sibling_joined, emergency_release
    )
    collection = asyncio.create_task(
        _run_process_operations(
            AsyncMock(),
            operations=(("blocking", block), ("trigger", trigger)),
            stop_event=asyncio.Event(),
        )
    )
    try:
        result = await _join_test_task(collection)
        if type(result) is not int:
            raise AssertionError(
                "process operation group returned a non-integer result"
            )
        return result
    finally:
        emergency_release.set()
        if not collection.done():
            await _join_test_task(collection)


def _blocking_lane(
    started: asyncio.Event,
    joined: asyncio.Event,
    emergency_release: asyncio.Event,
) -> _TestLaneOperation:
    async def block(_pace: _TestPace) -> int:
        started.set()
        try:
            await emergency_release.wait()
        finally:
            joined.set()
        return 0

    return block


def _cleanup_facts(
    identity: AnalysisImplementationIdentity,
    resource_name: str = "runtime",
) -> dict[str, str]:
    return {
        "identity.implementation_ref": identity.implementation_ref,
        "identity.analysis_kind_ref": identity.analysis_kind_ref,
        "identity.runner_ref": identity.runner_ref,
        "resource_name": resource_name,
    }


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


def _startup_patches(
    events: list[str], spec: ConfiguredAnalysisLane | None = None
):
    def construct_terminal_store(
        path: Path,
        **_arguments: object,
    ) -> _NoTerminalIntents:
        events.append(f"terminal_path:{path}")
        return _NoTerminalIntents(events)

    return patch.multiple(
        "magnet_provider.provider_process",
        _load_startup_inputs=Mock(
            return_value=(
                _process_plan(drain_timeout=330, spec=spec),
                _signing_credential(),
            )
        ),
        _open_server_http_client=Mock(
            return_value=_TrackedCloseOwner("server", events=events)
        ),
        ProviderHttpClient=Mock(
            return_value=_TrackedProviderClient(events)
        ),
        _prepare_product_hello=Mock(return_value=sentinel.hello_command),
        FileTerminalIntentStore=Mock(side_effect=construct_terminal_store),
        _recover_terminal_intent=AsyncMock(
            side_effect=lambda **_arguments: events.append("terminal_recovery")
        ),
    )


def _multi_lane_runtime_patches(
    plan: ConfiguredProvider,
    open_store: object,
    run_operations: object,
):
    return patch.multiple(
        "magnet_provider.provider_process",
        _load_startup_inputs=Mock(
            return_value=(plan, _signing_credential())
        ),
        _open_server_http_client=Mock(return_value=_TrackedCloseOwner("server")),
        ProviderHttpClient=Mock(
            return_value=_TrackedProviderClient([])
        ),
        FileTerminalIntentStore=open_store,
        _run_process_operations=run_operations,
        _publish_status=Mock(),
    )


class _MultiLaneAssemblyProbe:
    def __init__(self, product: ProviderProduct) -> None:
        self.plan = _multi_implementation_plan(product)
        self.close_events: list[str] = []
        self.stores = (
            _NamedTerminalIntents("first", self.close_events),
            _NamedTerminalIntents("second", self.close_events),
        )
        self._remaining_stores = iter(self.stores)
        self.opened_paths: list[str] = []
        self.lane_start_open_counts: list[int] = []

    def open_store(self, path: Path, **_arguments: object) -> object:
        self.opened_paths.append(path.name)
        return next(self._remaining_stores)

    async def run_operations(
        self, _pace: object, *, operations: object, **_arguments: object
    ) -> int:
        self.lane_start_open_counts.append(len(self.opened_paths))
        return 0

    def assert_evidence(self, test: unittest.TestCase) -> None:
        test.assertEqual(self.opened_paths, self._expected_paths())
        test.assertEqual(self.lane_start_open_counts, [2])
        test.assertEqual(self.close_events, ["second_close", "first_close"])

    @staticmethod
    def _expected_paths() -> list[str]:
        return [
            "terminal-intent.fixture.v1.json",
            "terminal-intent.fixture-two.v1.json",
        ]


class _MultiLaneActivationFailureProbe:
    def __init__(self) -> None:
        base = _multi_implementation_product()
        self.base_implementations = base.implementations
        self.failure = RuntimeError("private implementation activation failure")
        self.live_serving = asyncio.Event()
        self.live_joined = asyncio.Event()
        self.release_live = asyncio.Event()
        self.lifecycle_events: list[str] = []
        self.runtimes = tuple(
            self._runtime(item) for item in self.base_implementations
        )
        implementations = self._implementations()
        self.product = ProviderProduct("multi_fixture", implementations, Mock())
        self.plan = _multi_implementation_plan(self.product)
        self.stores = tuple(
            _NamedTerminalIntents(
                f"{item.identity.implementation_ref}_store", self.lifecycle_events
            )
            for item in self.base_implementations
        )

    def _runtime(self, implementation: AnalysisImplementation) -> Mock:
        identity = implementation.identity
        runtime = Mock()
        runtime.interrupt = AsyncMock()
        runtime.aclose = AsyncMock(
            side_effect=lambda: self.lifecycle_events.append(
                f"{identity.implementation_ref}_runtime_close"
            )
        )
        return runtime

    def _implementations(self) -> tuple[AnalysisImplementation, ...]:
        return tuple(self._implementation(index) for index in range(2))

    def _implementation(self, index: int) -> AnalysisImplementation:
        implementation = self.base_implementations[index]
        runtime = self.runtimes[index]

        def prepare() -> PreparedRuntimeActivation:
            activation = (
                self._fail_activation
                if index
                else lambda _runtime: _TrackingProcessor(
                    implementation.identity.analysis_kind_ref,
                    ready=True,
                )
            )
            return _prepared_activation(runtime, activation)

        return replace(implementation, prepare=prepare)

    def _fail_activation(self, _runtime: object) -> None:
        raise self.failure

    async def recover(
        self,
        *,
        identity: AnalysisImplementationIdentity,
        **_arguments: object,
    ):
        if identity is self.base_implementations[1].identity:
            await self.live_serving.wait()
        return None

    async def admit(
        self,
        *,
        lane: RunningAnalysisLane,
        **_arguments: object,
    ) -> int:
        identity = lane.identity
        if identity is not self.base_implementations[0].identity:
            raise AssertionError("failed runtime must not enter service")
        self.live_serving.set()
        try:
            await self.release_live.wait()
        finally:
            self.lifecycle_events.append("live_joined")
            self.live_joined.set()
        return 0

    def authority(
        self, implementation: AnalysisImplementation, *_arguments: object
    ) -> RunAuthority:
        return _fixture_authority(implementation)

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        with (
            self._patches(),
            patch.object(loop, "add_signal_handler"),
            patch.object(loop, "remove_signal_handler"),
        ):
            return await asyncio.wait_for(
                _run_provider(
                    self.product,
                    Path("/unused"),
                    maximum_shutdown_drain_seconds=330,
                ),
                1,
            )

    def _patches(self):
        return patch.multiple(
            "magnet_provider.provider_process",
            **self._boundary_replacements(),
            **self._lane_replacements(),
        )

    def _boundary_replacements(self) -> dict[str, object]:
        return {
            "_load_startup_inputs": Mock(
                return_value=(self.plan, _signing_credential())
            ),
            "_load_failure_policy": Mock(return_value=_FIXTURE_FAILURE_POLICY),
            "_construct_run_authority": Mock(side_effect=self.authority),
            "_open_server_http_client": Mock(
                return_value=_TrackedCloseOwner("server")
            ),
            "ProviderHttpClient": Mock(
                return_value=_TrackedProviderClient([])
            ),
            "FileTerminalIntentStore": Mock(side_effect=self.stores),
        }

    def _lane_replacements(self) -> dict[str, object]:
        return {
            "_recover_terminal_intent": AsyncMock(side_effect=self.recover),
            "_admit_serially": AsyncMock(side_effect=self.admit),
            "_publish_status": Mock(),
        }

    def assert_evidence(self, test: unittest.TestCase) -> None:
        test.assertTrue(self.live_joined.is_set())
        for runtime in self.runtimes:
            runtime.aclose.assert_awaited_once_with()
        joined = self.lifecycle_events.index("live_joined")
        runtime_closes = tuple(
            self.lifecycle_events.index(f"{item.identity.implementation_ref}_runtime_close")
            for item in self.base_implementations
        )
        test.assertLess(joined, min(runtime_closes))
        for item in self.base_implementations:
            test.assertEqual(
                self.lifecycle_events.count(
                    f"{item.identity.implementation_ref}_store_close"
                ),
                1,
            )
        test.assertEqual(
            self.lifecycle_events[-2:],
            ["fixture_two_store_close", "fixture_store_close"],
        )


class _MultiLaneCutoffProbe:
    def __init__(self) -> None:
        self.product, self.plan = self._product_plan()
        self.identities = tuple(
            item.identity for item in self.product.implementations
        )
        self.events: list[str] = []
        self.hello_published = asyncio.Event()
        self.started = self._events_by_identity()
        self.interrupted = self._events_by_identity()
        self.forced_events: list[asyncio.Event] = []
        self.handlers: dict[signal.Signals, object] = {}
        self.server = _CutoffObservingServer(
            self.events, self.forced_events
        )
        self.runtimes = self._runtimes()
        self.stores = {
            item.implementation_ref: _NoTerminalIntents(self.events)
            for item in self.identities
        }

    @staticmethod
    def _product_plan() -> tuple[ProviderProduct, ConfiguredProvider]:
        product = _multi_implementation_product()
        plan = _multi_implementation_plan(product)
        return product, replace(
            plan, shared=_shared_policy(drain_timeout=0.001)
        )

    def _events_by_identity(self) -> dict[str, asyncio.Event]:
        return {
            item.implementation_ref: asyncio.Event() for item in self.identities
        }

    def _runtimes(self) -> dict[str, _TrackedInterruptOwner]:
        return {
            item.implementation_ref: self._runtime(item)
            for item in self.identities
        }

    def _runtime(
        self, identity: AnalysisImplementationIdentity
    ) -> _TrackedInterruptOwner:
        runtime = _TrackedInterruptOwner(
            identity.implementation_ref,
            events=self.events,
            closed_event=self.interrupted[identity.implementation_ref],
        )
        return runtime

    async def run_lane(self, pace: object, **arguments: object) -> int:
        resources = arguments["resources"]
        if not isinstance(resources, _AnalysisLaneResources):
            raise AssertionError("lane resources must retain their exact owner")
        lane = _activate_analysis_lane(resources, arguments["credential"])
        identity = lane.identity
        if resources.terminal_intents is not self.stores[
            identity.implementation_ref
        ]:
            raise AssertionError("lane must retain its terminal-intent store")
        if lane.runtime_owner is not resources.runtime_owner:
            raise AssertionError("resources must publish the activated runtime")
        forced_shutdown = self._require_cutoff(arguments, pace)
        await self._observe_cutoff(identity, pace, forced_shutdown)
        return 0

    def _require_cutoff(
        self, arguments: dict[str, object], pace: object
    ) -> asyncio.Event:
        forced_shutdown = arguments["forced_shutdown"]
        if type(forced_shutdown) is not asyncio.Event or not callable(pace):
            raise AssertionError("lane cutoff ports must retain exact types")
        self.forced_events.append(forced_shutdown)
        return forced_shutdown

    async def _observe_cutoff(
        self,
        identity: AnalysisImplementationIdentity,
        pace: object,
        forced_shutdown: asyncio.Event,
    ) -> None:
        if not callable(pace):
            raise AssertionError("lane pace must be callable")
        self.started[identity.implementation_ref].set()
        if not await pace(None, 1_000):
            raise AssertionError("lane must observe the process stop")
        await self.interrupted[identity.implementation_ref].wait()
        if not forced_shutdown.is_set():
            raise AssertionError("runtime interruption must follow cutoff")
        self.events.append(f"{identity.implementation_ref}_lane_joined")

    def add_handler(self, handled: signal.Signals, callback: object) -> None:
        self.handlers[handled] = callback

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        with (
            self._patches(),
            patch.object(
                loop, "add_signal_handler", side_effect=self.add_handler
            ),
            patch.object(loop, "remove_signal_handler"),
        ):
            return await self._run_and_stop()

    async def _run_and_stop(self) -> int:
        serving = asyncio.create_task(
            _run_provider(
                self.product,
                Path("/unused"),
                maximum_shutdown_drain_seconds=330,
            )
        )
        await asyncio.gather(
            *(item.wait() for item in self.started.values()),
            self.hello_published.wait(),
        )
        self._signal_stop()
        return await serving

    def _signal_stop(self) -> None:
        handler = self.handlers[signal.SIGTERM]
        if not callable(handler):
            raise AssertionError("SIGTERM handler must be callable")
        handler()

    def _patches(self):
        return patch.multiple(
            "magnet_provider.provider_process",
            **self._boundary_replacements(),
            **self._lane_replacements(),
        )

    def _boundary_replacements(self) -> dict[str, object]:
        return {
            "_load_startup_inputs": Mock(
                return_value=(self.plan, _signing_credential())
            ),
            "_open_server_http_client": Mock(return_value=self.server),
            "ProviderHttpClient": Mock(
                return_value=_TrackedProviderClient(
                    self.events,
                    hello_published=self.hello_published,
                )
            ),
            "_prepare_product_hello": Mock(return_value=sentinel.hello_command),
            "FileTerminalIntentStore": Mock(side_effect=tuple(self.stores.values())),
            "_prepare_lane_activation": Mock(side_effect=self.prepare_activation),
        }

    def _lane_replacements(self) -> dict[str, object]:
        return {
            "_run_analysis_lane": AsyncMock(side_effect=self.run_lane),
            "_publish_status": Mock(),
        }

    def prepare_activation(
        self, spec: ConfiguredAnalysisLane, _credential: object
    ) -> tuple[PreparedRuntimeActivation, RunAuthority]:
        identity = spec.implementation.identity
        prepared = _prepared_activation(
            self.runtimes[identity.implementation_ref],
            lambda _runtime: _TrackingProcessor(
                identity.analysis_kind_ref, ready=True
            ),
        )
        return prepared, _fixture_authority(spec.implementation)

    def assert_evidence(self, test: unittest.TestCase) -> None:
        test.assertIs(self.forced_events[0], self.forced_events[1])
        test.assertEqual(self.events.count("hello_publish"), 1)
        server_close = self.events.index("server_close")
        for identity in self.identities:
            interrupt = f"{identity.implementation_ref}_interrupt"
            joined = f"{identity.implementation_ref}_lane_joined"
            test.assertEqual(self.events.count(interrupt), 1)
            test.assertEqual(self.events.count(joined), 1)
            test.assertLess(server_close, self.events.index(interrupt))
            test.assertLess(
                self.events.index(interrupt), self.events.index(joined)
            )


async def _run_multi_lane_provider(
    product: ProviderProduct,
    plan: ConfiguredProvider,
    open_store: object,
    run_operations: object,
) -> int:
    loop = asyncio.get_running_loop()
    with (
        _multi_lane_runtime_patches(plan, open_store, run_operations),
        patch.object(loop, "add_signal_handler"),
        patch.object(loop, "remove_signal_handler"),
    ):
        return await _run_provider(
            product, Path("/unused"), maximum_shutdown_drain_seconds=330
        )


async def _second_store_failure_evidence(
    product: ProviderProduct,
) -> tuple[RuntimeError, RuntimeError, AsyncMock, list[str]]:
    events: list[str] = []
    failure = RuntimeError("private second store failure")
    open_store = Mock(
        side_effect=(_NoTerminalIntents(events), failure)
    )
    run_operations = AsyncMock()
    try:
        await _run_multi_lane_provider(
            product,
            _multi_implementation_plan(product),
            open_store,
            run_operations,
        )
    except RuntimeError as error:
        return error, failure, run_operations, events
    raise AssertionError("second terminal store unexpectedly opened")


def _fixture_implementation() -> AnalysisImplementation:
    return AnalysisImplementation(
        identity=_FIXTURE_IDENTITY,
        result_schema_id="fixture.result.v1",
        maximum_result_bytes=1024,
        failure_policy_path=Path("/fixture.failure-policy.toml"),
        parse_failure_policy=Mock(return_value=_FIXTURE_FAILURE_POLICY),
        terminal_state_slot="terminal-intent.fixture.v1.json",
        hello_description_path=Path("/fixture/hello.md"),
        prepare=Mock(),
    )


def _configured_lane_with_runtime_events(
    runtime: object,
    events: list[str],
    *,
    processor: object | None = None,
) -> ConfiguredAnalysisLane:
    if processor is None:
        processor = _FixtureReadyProcessor()

    def construct_owner() -> object:
        events.append("construct")
        return runtime

    def activate_owner(*_arguments: object) -> object:
        events.append("activate")
        return processor

    def prepare_activation() -> PreparedRuntimeActivation:
        events.append("prepare_activation")
        return _prepared_activation(
            runtime,
            activate_owner,
            construct_owner=construct_owner,
        )

    return _lane_spec(
        _fixture_implementation(),
        _lane_policy(),
        prepare_activation,
    )


def _configured_lane_with_activation(
    runtime: object,
    activate_owner: object,
    *,
    construct_owner: object | None = None,
    processor: object | None = None,
) -> ConfiguredAnalysisLane:
    if processor is None:
        processor = _FixtureReadyProcessor()

    def activate(runtime_owner: AnalysisRuntimeOwner) -> object:
        cast(Callable[[AnalysisRuntimeOwner], object], activate_owner)(runtime_owner)
        return processor

    def prepare_activation() -> PreparedRuntimeActivation:
        return _prepared_activation(
            runtime,
            activate,
            construct_owner=construct_owner,
        )

    return _lane_spec(
        _fixture_implementation(),
        _lane_policy(),
        Mock(side_effect=prepare_activation),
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


def _v1_2_preparation_failure(
    reader: Mock,
) -> _AnalysisImplementationPreparationStartupError:
    with patch(
        "magnet_provider.provider_process._load_failure_policy",
        return_value=_FIXTURE_FAILURE_POLICY,
    ), patch(
        "magnet_provider.analysis_implementation.read_bounded_regular_file",
        new=reader,
    ):
        try:
            _prepare_lane_activation(_v1_2_spec(), _signing_credential())
        except _AnalysisImplementationPreparationStartupError as error:
            return error
    raise AssertionError("implementation preparation unexpectedly succeeded")


def _product(
    implementation: AnalysisImplementation | None = None,
) -> ProviderProduct:
    if implementation is None:
        implementation = _fixture_implementation()
    return ProviderProduct(
        product_id="fixture",
        implementations=(replace(implementation, prepare=Mock()),),
        decode_policy=Mock(),
    )


def _multi_implementation_product() -> ProviderProduct:
    first = _unopened_implementation()
    second = replace(
        _unopened_implementation(),
        identity=AnalysisImplementationIdentity(
            "fixture_two",
            "fixture_two_analysis",
            "fixture_two_runner",
            "fixture_two.runner.v1",
        ),
        terminal_state_slot="terminal-intent.fixture-two.v1.json",
    )
    return ProviderProduct(
        product_id="multi_fixture",
        implementations=(first, second),
        decode_policy=Mock(),
    )


def _product_with_hello_descriptions(
    paths: tuple[Path, ...],
) -> ProviderProduct:
    product = _multi_implementation_product()
    implementations = tuple(
        replace(item, hello_description_path=path)
        for item, path in zip(product.implementations, paths, strict=True)
    )
    return replace(product, implementations=implementations)


def _hello_descriptions(command: PreparedProviderHello) -> list[str]:
    document = json.loads(command.canonical_body)
    return [
        offering["description"] for offering in document["analysis_offerings"]
    ]


def _multi_implementation_plan(
    product: ProviderProduct,
) -> ConfiguredProvider:
    return ConfiguredProvider(
        "fixture.config.v1",
        _shared_policy(drain_timeout=330),
        tuple(
            ConfiguredAnalysisLane(implementation, _lane_policy())
            for implementation in product.implementations
        ),
    )


def _unexpected_store_close_fixture() -> tuple[
    list[str],
    tuple[tuple[AnalysisImplementationIdentity, _NoTerminalIntents], ...],
    AnalysisImplementationIdentity,
]:
    events: list[str] = []
    product = _multi_implementation_product()
    first, second = (
        item.identity for item in product.implementations
    )
    stores = (
        (first, _NamedTerminalIntents("first", events)),
        (second, _UnexpectedCloseTerminalIntents("second", events)),
    )
    return events, stores, second


def _unopened_implementation() -> AnalysisImplementation:
    return _fixture_implementation()


def _ready_runtime() -> Mock:
    runtime = Mock()
    runtime.interrupt = AsyncMock()
    runtime.aclose = AsyncMock()
    return runtime


async def _run_with_implementation(
    spec: ConfiguredAnalysisLane,
    admit: AsyncMock,
    events: list[str],
) -> int:
    implementation = spec.implementation
    loop = asyncio.get_running_loop()
    with (
        _startup_patches(events, spec),
        _implementation_process_patches(admit, events, implementation),
        patch.object(loop, "add_signal_handler"),
        patch.object(loop, "remove_signal_handler"),
    ):
        return await _run_provider(
            _product(implementation),
            Path("/unused"), maximum_shutdown_drain_seconds=330
        )


def _implementation_process_patches(
    admit: AsyncMock,
    events: list[str],
    implementation: AnalysisImplementation,
):
    def load_policy(*_arguments: object) -> AnalysisFailurePolicy:
        events.append("failure_policy")
        return _FIXTURE_FAILURE_POLICY

    def construct_authority(*_arguments: object) -> RunAuthority:
        events.append("authority")
        return _fixture_authority(implementation)

    return patch.multiple(
        "magnet_provider.provider_process",
        _load_failure_policy=Mock(side_effect=load_policy),
        _construct_run_authority=Mock(side_effect=construct_authority),
        _publish_status=Mock(),
        _admit_serially=admit,
    )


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


class _NamedTerminalIntents(_NoTerminalIntents):
    def __init__(self, name: str, events: list[str]) -> None:
        super().__init__()
        self._name = name
        self._close_events = events

    def close(self) -> None:
        self._close_events.append(f"{self._name}_close")


class _UnexpectedCloseTerminalIntents(_NamedTerminalIntents):
    def close(self) -> None:
        super().close()
        raise RuntimeError("private terminal store close failure")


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
        "provider_client": object(),
        "status_board": _status_board(status_path, stop),
        "forced_shutdown": asyncio.Event(),
        "poll_interval": 1,
        "pace": AsyncMock(),
    }


def _lane_executor_arguments(
    *,
    stop_event: asyncio.Event | None = None,
    resources: _AnalysisLaneResources | None = None,
) -> dict[str, object]:
    stop = stop_event or asyncio.Event()
    if resources is None:
        resources = _lane_executor_resources()
    return {
        "resources": resources,
        "credential": _signing_credential(),
        "provider_client": object(),
        "status_board": _status_board(Path("/unused"), stop),
        "pace": AsyncMock(),
        "forced_shutdown": asyncio.Event(),
    }


def _lane_executor_resources() -> _AnalysisLaneResources:
    return _AnalysisLaneResources(
        _lane_spec(E01_IMPLEMENTATION, _lane_policy(), Mock()),
        Mock(),
    )


async def _join_test_task(task: asyncio.Task[object]) -> object:
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=1)
    except TimeoutError:
        task.cancel()
        await _join_task(task)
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
) -> _ProviderStatusBoard:
    return _ProviderStatusBoard(
        path,
        (_ADMISSION_IDENTITY.implementation_ref,),
        asyncio.Event() if stop_event is None else stop_event,
    )


def _ready_status_board(
    path: Path = Path("/unused"),
    stop_event: asyncio.Event | None = None,
) -> _ProviderStatusBoard:
    board = _status_board(path, stop_event)
    with patch("magnet_provider.provider_process._publish_status"):
        board.set_runner_ready(_ADMISSION_IDENTITY.implementation_ref, True)
        board.set_feed_available(_ADMISSION_IDENTITY.implementation_ref, True)
    return board


def _process_plan(
    *,
    drain_timeout: float,
    spec: ConfiguredAnalysisLane | None = None,
) -> ConfiguredProvider:
    if spec is None:
        spec = _lane_spec(E01_IMPLEMENTATION, _lane_policy(), Mock())
    return ConfiguredProvider(
        config_schema_id="fixture.config.v1",
        shared=_shared_policy(drain_timeout=drain_timeout),
        lanes=(spec,),
    )


def _shared_policy(*, drain_timeout: float) -> ProviderSharedPolicy:
    return ProviderSharedPolicy(
        server_a_origin="https://api.example.test",
        server_a_http_io_timeout_seconds=30,
        server_a_tls_ca_certificate_path=None,
        shutdown_drain_timeout_seconds=drain_timeout,
        hello_display_name="Fixture provider",
        hello_description="Fixture service",
        hello_publication_interval_seconds=60,
    )


def _lane_spec(
    implementation: AnalysisImplementation,
    policy: AnalysisLanePolicy,
    prepare: AnalysisImplementationPreparer,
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


def _credential(
    private_key: Ed25519PrivateKey,
    *,
    public_key: Ed25519PrivateKey | None = None,
) -> bytes:
    public_source = private_key if public_key is None else public_key
    document = {
        "algorithm": "ed25519",
        "credential_ref": "credential:run-fw-a-ed25519",
        "principal_ref": "provider:fw-a",
        "private_key_pkcs8_pem": private_key.private_bytes(
            Encoding.PEM,
            PrivateFormat.PKCS8,
            NoEncryption(),
        ).decode("ascii"),
        "profile": "run",
        "public_key_spki_der_b64": b64encode(
            public_source.public_key().public_bytes(
                Encoding.DER,
                PublicFormat.SubjectPublicKeyInfo,
            )
        ).decode("ascii"),
        "schema_id": _CREDENTIAL_SCHEMA_ID,
    }
    return canonical_json_bytes(document) + b"\n"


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
_E01_BINDING_CONFIG = """\
schema_id = "magnet.provider.binding.e01.config.v1"

[runner]
startup_timeout_seconds = 45
request_timeout_seconds = 300

[interpreter]
request_timeout_seconds = 25
turn_timeout_seconds = 60
interpretation_timeout_seconds = 240
"""
if __name__ == "__main__":
    unittest.main()
