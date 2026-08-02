"""Prove process-root composition, readiness, recovery, and bounded shutdown."""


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


from magnet_provider.analysis_lane_service import (
    AnalysisImplementationPreparationStartupError,
    AnalysisLaneService,
    InvalidAnalysisRuntimeOwnerStartupError,
)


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
    _OperationExitedEarly,
    _ProcessOperationFailed,
    _StartupValidationError,
    _close_server_and_implementations,
    _close_terminal_intent_stores,
    _configure_process_logging,
    _join_cleanup_task,
    _load_config,
    _load_startup_inputs,
    _load_server_tls_trust,
    _load_signing_credential,
    _prepare_product_hello,
    _prepare_provider_http_profile,
    main,
    _publish_provider_hello,
    _read_regular_file,
    _report_cleanup_failure,
    _run_process_operations,
    _run_provider,
    _run_with_shutdown_drain,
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

    def test_status_commands_preserve_output_and_healthcheck_contract(self) -> None:
        product = _product()
        cases = (
            ("healthcheck", "ready", 0, None),
            ("healthcheck", "unready:runner", 1, None),
            ("status", "unready:runner", 0, "unready:runner"),
        )
        for command, status, expected_exit, expected_output in cases:
            with self.subTest(command=command, status=status), patch(
                "magnet_provider.provider_process.read_provider_status",
                return_value=status,
            ), patch("builtins.print") as output:
                self.assertEqual(main(product, [command]), expected_exit)
                if expected_output is None:
                    output.assert_not_called()
                else:
                    output.assert_called_once_with(expected_output)

        for command in ("healthcheck", "status"):
            with self.subTest(command=command, invalid=True), patch(
                "magnet_provider.provider_process.read_provider_status",
                side_effect=ValueError("provider status is invalid"),
            ), patch("builtins.print") as output:
                self.assertEqual(main(product, [command]), 1)
                output.assert_not_called()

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
            side_effect=AnalysisImplementationPreparationStartupError(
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
            "magnet_provider.provider_process.validate_analysis_lane_startup",
            side_effect=record("implementation", None),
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
            "magnet_provider.provider_process.validate_analysis_lane_startup",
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
            "magnet_provider.analysis_lane_service._load_failure_policy",
            side_effect=load_policy,
        ), patch(
            "magnet_provider.analysis_implementation.read_bounded_regular_file",
            return_value=_E01_BINDING_CONFIG.encode("utf-8"),
        ), patch(
            "magnet_provider.analysis_lane_service._construct_run_authority",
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
            "magnet_provider.analysis_lane_service._admit_serially",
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



class ProviderLaneServiceCompositionTests(unittest.IsolatedAsyncioTestCase):
    async def test_activation_failure_closes_published_owner_before_serving(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        admit = AsyncMock()
        spec = _configured_lane_with_runtime_events(
            runtime,
            events,
            processor=_TrackingProcessor("other_analysis", ready=True),
        )
        with self.assertRaises(InvalidAnalysisRuntimeOwnerStartupError) as raised:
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

    async def test_invalid_cleanup_port_prevents_resource_preparation(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        runtime.aclose = None
        prepare = Mock()
        spec = _configured_lane_with_activation(runtime, prepare)
        admit = AsyncMock()

        with self.assertRaises(InvalidAnalysisRuntimeOwnerStartupError) as raised:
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
                "magnet_provider.analysis_lane_service._recover_terminal_intent",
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
            "magnet_provider.analysis_lane_service._load_failure_policy",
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
            "magnet_provider.provider_status._replace_status",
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

_RUNTIME_ORDER_EVENTS = (
    "terminal_recovery",
    "failure_policy",
    "prepare_activation",
    "authority",
    "construct",
    "activate",
    "admit",
)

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
            real_publish = _replace_status

            def publish(path: Path, value: str) -> None:
                real_publish(path, value)
                if value == "stopping":
                    stopping_published.set()

            with patch(
                "magnet_provider.analysis_lane_service.run_one",
                side_effect=run_selected,
            ), patch(
                "magnet_provider.provider_status._replace_status",
                side_effect=publish,
            ):
                status_board = _status_board(status_path, stop)
                lane = _running_lane_for_processor()
                service = AnalysisLaneService(
                    lane.configured,
                    _NoTerminalIntents(),
                )

                async def serve(operation_pace: object) -> int:
                    return await service.run(
                        credential=_signing_credential(),
                        provider_client=provider,
                        status_board=status_board,
                        forced_shutdown=asyncio.Event(),
                        pace=operation_pace,
                    )

                with patch.object(
                    AnalysisLaneService,
                    "activate",
                    return_value=lane,
                ):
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
        services = (
            _cleanup_service(E01_IMPLEMENTATION.identity, first_runtime),
            _cleanup_service(_FIXTURE_IDENTITY, second_runtime),
        )

        event_logging = ProviderEventLogging.load()
        with self.assertLogs("magnet_provider", logging.WARNING) as logs:
            closing = asyncio.create_task(
                _close_server_and_implementations(
                    server_http,
                    services,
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

    return _process_patches_with_status(
        _load_startup_inputs=Mock(
            return_value=(
                _process_plan(drain_timeout=330, spec=spec),
                _signing_credential(),
            )
        ),
        _open_server_http_client=Mock(
            return_value=_TrackedCloseOwner("server", events=events)
        ),
        ProviderHttpClient=Mock(return_value=_TrackedProviderClient(events)),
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
    return _process_patches_with_status(
        _load_startup_inputs=Mock(
            return_value=(plan, _signing_credential())
        ),
        _open_server_http_client=Mock(return_value=_TrackedCloseOwner("server")),
        ProviderHttpClient=Mock(
            return_value=_TrackedProviderClient([])
        ),
        FileTerminalIntentStore=open_store,
        _run_process_operations=run_operations,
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
        return _process_patches_with_status(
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

    async def run_lane(
        self,
        service: AnalysisLaneService,
        pace: object,
        **arguments: object,
    ) -> int:
        lane = service.activate(arguments["credential"])
        identity = lane.identity
        if service.terminal_intents is not self.stores[
            identity.implementation_ref
        ]:
            raise AssertionError("lane must retain its terminal-intent store")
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
        return _process_patches_with_status(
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
            "lane_run": AsyncMock(side_effect=self.run_lane),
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
    tuple[AnalysisLaneService, ...],
    AnalysisImplementationIdentity,
]:
    events: list[str] = []
    product = _multi_implementation_product()
    first, second = (
        item.identity for item in product.implementations
    )
    services = (
        AnalysisLaneService(
            _lane_spec(product.implementations[0], _lane_policy(), Mock()),
            _NamedTerminalIntents("first", events),
        ),
        AnalysisLaneService(
            _lane_spec(product.implementations[1], _lane_policy(), Mock()),
            _UnexpectedCloseTerminalIntents("second", events),
        ),
    )
    return events, services, second


def _cleanup_service(
    identity: AnalysisImplementationIdentity,
    runtime: _TrackedInterruptOwner,
) -> Mock:
    service = Mock(spec=AnalysisLaneService)
    service.identity = identity
    service.interrupt = runtime.interrupt
    service.aclose = runtime.aclose
    return service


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

    return _process_patches_with_status(
        _load_failure_policy=Mock(side_effect=load_policy),
        _construct_run_authority=Mock(side_effect=construct_authority),
        _admit_serially=admit,
    )


def _process_patches_with_status(**replacements: object) -> ExitStack:
    service_names = {
        "_admit_serially",
        "_construct_run_authority",
        "_load_failure_policy",
        "_prepare_lane_activation",
        "_recover_terminal_intent",
    }
    service = {
        name: value
        for name, value in replacements.items()
        if name in service_names
    }
    process = {
        name: value
        for name, value in replacements.items()
        if name not in service_names and name != "lane_run"
    }
    with ExitStack() as stack:
        stack.enter_context(
            patch("magnet_provider.provider_status._replace_status")
        )
        if process:
            stack.enter_context(
                patch.multiple("magnet_provider.provider_process", **process)
            )
        if service:
            stack.enter_context(
                patch.multiple("magnet_provider.analysis_lane_service", **service)
            )
        if "lane_run" in replacements:
            replacement = replacements["lane_run"]

            async def run_service(
                service: AnalysisLaneService,
                *arguments: object,
                **keywords: object,
            ) -> int:
                if not callable(replacement):
                    raise AssertionError("lane run replacement must be callable")
                return await replacement(service, *arguments, **keywords)

            stack.enter_context(
                patch.object(
                    AnalysisLaneService,
                    "run",
                    run_service,
                )
            )
        return stack.pop_all()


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


async def _join_test_task(task: asyncio.Task[object]) -> object:
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=1)
    except TimeoutError:
        task.cancel()
        await _join_task(task)
        raise


def _status_board(
    path: Path = Path("/unused"),
    stop_event: asyncio.Event | None = None,
) -> ProviderStatusBoard:
    return ProviderStatusBoard(
        path,
        (_ADMISSION_IDENTITY.implementation_ref,),
        asyncio.Event() if stop_event is None else stop_event,
    )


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
