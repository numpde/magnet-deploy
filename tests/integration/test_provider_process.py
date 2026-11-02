"""Prove process-root composition, readiness, recovery, and bounded shutdown."""

from __future__ import annotations

from provider_policy_fixture import runtime_policy_for_example

from provider_core.delivery_client import DeliveryEndpoint
from provider_core.ownership import AttemptClaims, LiveAttemptLimits

import ast
import asyncio
from base64 import b64encode
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime
import io
import json
import logging
from itertools import count
from pathlib import Path
import runpy
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import tokenize
from types import SimpleNamespace
import unittest
import httpx
from http_sf import parse as parse_structured_field
from typing import cast
from unittest.mock import AsyncMock, call, Mock, patch, sentinel

import magnet_provider.provider_events as _events
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from magnet_provider.analysis_contract import (
    AnalysisFailurePolicy,
    AnalysisFailureRule,
    RunAuthority,
)
from magnet_provider.analysis_implementation import (
    AnalysisImplementation,
    AnalysisImplementationIdentity,
    ScientificRetryPolicyError,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.diagnostic_text import core_failure_diagnostic
from magnet_provider.analysis_lane import ConfiguredAnalysisLane
from magnet_provider.analysis_lane_service import (
    AnalysisImplementationPreparationStartupError,
    AnalysisLaneService,
    InvalidAnalysisRuntimeStartupError,
)
from magnet_provider_bindings.e_01_jvae_nmrexp import binding as e01_binding
from magnet_provider_bindings.e_01_jvae_nmrexp.binding import (
    E01_IMPLEMENTATION,
)
from magnet_provider_bindings.e_02_ch_nmrexp import binding as e02_binding
from magnet_provider.analysis_runtime import (
    AnalysisRuntimeOwner,
    PreparedRuntimeActivation,
)
from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
)
from magnet_provider.provider_process import (
    _StartupValidationError,
    _configure_process_logging,
    _load_config,
    _load_startup_inputs,
    _load_server_https_settings,
    _load_signing_credential,
    _read_configured_hello_offerings,
    _prepare_api_settings,
    main,
    _publish_provider_hello,
    _read_regular_file,
    _run_provider_lifecycle,
    _run_provider,
    _validate_startup,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from provider_core.api import ApiFailure, ProviderAPI
from provider_core.chat import ChatFailed
from provider_core.hello import AnalysisOffering, HelloAccepted
from provider_core.transport import HttpResponse, HttpTransport
from magnet_provider.provider_policy import (
    AnalysisLanePolicy,
    ProviderSharedPolicy,
    ProviderDeliveryPolicy,
)
from magnet_provider.provider_product import (
    ConfiguredProvider,
    DecodedProviderPolicy,
    ProviderProduct,
)
from magnet_provider.provider_status import ProviderStatusBoard
from magnet_provider.provider_supervision import run_process_operations
from magnet_provider_products.default import PRODUCT
from provider_core.credential import (
    ProviderCredential,
)
from magnet_provider.signing_identity import ProviderSigningIdentity
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


_RUNTIME_ORDER_EVENTS = (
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
)


_ADMISSION_IDENTITY = E01_IMPLEMENTATION.identity


_FIXTURE_FAILURE_POLICY = AnalysisFailurePolicy(
    rules=(AnalysisFailureRule("fixture_failure", None),)
)


_SIGNING_IDENTITY = ProviderSigningIdentity(
    profile="run",
    provider_ref="provider:nmr-core",
    credential_ref="credential:run-nmr-core-ed25519",
)


class _ProviderProcessTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        lifetime_root = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(lifetime_root)
        root.chmod(0o700)
        self.enterContext(patch(
            "magnet_provider.provider_process._PROVIDER_LIFETIME_ROOT", root,
        ))


class ProviderProxyConfigurationTests(_ProviderProcessTestCase):
    def setUp(self):
        super().setUp()
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.config_path = Path(directory) / "provider.toml"
        self.config_path.write_text(_CONFIG, encoding="utf-8")
        self.config_path.chmod(0o600)

    async def test_check_api_builds_transport_from_decoded_proxy_and_preserves_origin(self):
        from magnet_provider.provider_process import _check_api

        readers = []

        async def read(api, **_query):
            readers.append(api)

        with patch("magnet_provider.provider_process._load_signing_credential", return_value=(_signing_credential(), b"credential")), patch(
            "provider_core.api_config.HttpTransport", wraps=HttpTransport,
        ) as transport, patch.object(ProviderAPI, "jobs", read):
            result = await _check_api(PRODUCT, self.config_path, maximum_shutdown_drain_seconds=330)

        self.assertEqual(result, 0)
        self.assertEqual(len(readers), 1)
        self.assertEqual(readers[0].origin, "https://api.example.test")
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(transport.call_args.kwargs["proxy_socket"], "/run/provider-api/proxy.sock")

    async def test_run_builds_transports_from_decoded_proxy_and_preserves_origin(self):
        loop = asyncio.get_running_loop()
        with patch("magnet_provider.provider_process._load_signing_credential", return_value=(_signing_credential(), b"credential")), patch(
            "provider_core.api_config.HttpTransport", wraps=HttpTransport,
        ) as transport, patch("magnet_provider.provider_process.ProviderAPI", wraps=ProviderAPI) as api, patch(
            "magnet_provider.provider_process.run_with_shutdown_drain", new=AsyncMock(return_value=0),
        ), patch.object(AnalysisLaneService, "prepare"), patch.object(loop, "add_signal_handler"), patch.object(loop, "remove_signal_handler"):
            result = await _run_provider(PRODUCT, self.config_path, maximum_shutdown_drain_seconds=330)

        self.assertEqual(result, 0)
        self.assertEqual(transport.call_count, 1 + len(PRODUCT.implementations))
        self.assertEqual(api.call_count, transport.call_count)
        for call in transport.call_args_list:
            self.assertEqual(call.kwargs["proxy_socket"], "/run/provider-api/proxy.sock")
        for call in api.call_args_list:
            self.assertEqual(call.args[0].origin, "https://api.example.test")

    async def test_outbox_receives_original_startup_credential_and_ca_after_files_change(self):
        from provider_core.attempt_record import TerminalOperation
        from provider_core.attempt_request import fail_body
        from provider_core.delivery_store import DeliveryOutcome, DeliveryQueue, QueueLimits
        from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state, ipc = root / "state", root / "ipc"
            state.mkdir(mode=0o700)
            ipc.mkdir(mode=0o700)
            key = Ed25519PrivateKey.generate()
            credential_bytes = _credential(key)
            credential_path = root / "credential.json"
            credential_path.write_bytes(credential_bytes)
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture CA")])
            certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                           .public_key(key.public_key()).serial_number(1)
                           .not_valid_before(datetime(2024, 1, 1, tzinfo=UTC))
                           .not_valid_after(datetime(2034, 1, 1, tzinfo=UTC)).sign(key, None))
            ca_bytes = certificate.public_bytes(Encoding.PEM)
            ca_path = root / "ca.pem"
            ca_path.write_bytes(ca_bytes)
            socket_path = ipc / "outbox.sock"
            config_path = root / "provider.toml"
            config_path.write_text(_CONFIG.replace(
                'origin = "https://api.example.test"',
                f'origin = "https://api.example.test"\ntls_ca_certificate_path = "{ca_path}"',
            ).replace('/run/provider-delivery/api.sock', str(socket_path)))
            queue = DeliveryQueue(state, limits=QueueLimits(2, 8192, 2, 8192))
            inbox = SharedDeliveryInbox(queue, SharedDeliverySocket(socket_path, None), request_seconds=5,
                                        on_accepted=Mock(), on_failure=Mock())
            await inbox.start()
            attempt = "execution_attempt:sha256:" + "a" * 64
            outcome = DeliveryOutcome("https://api.example.test", "provider:nmr-core", "job:queue", attempt,
                                      TerminalOperation.FAIL, fail_body(attempt, "provider_interrupted", "fixture"))

            async def submit_after_replacement(operations, **_settings):
                credential_path.write_bytes(b"replacement credential")
                ca_path.write_bytes(b"replacement CA")
                lifecycle = operations.keywords["operations"][0][1]
                client = lifecycle.keywords["new_delivery_client"]()
                try:
                    acknowledgement = await client.submit(outcome)
                    self.assertEqual(acknowledgement["body_sha256"], outcome.body_sha256)
                finally:
                    await client.retire()
                return 0

            loop = asyncio.get_running_loop()
            try:
                with patch("magnet_provider.provider_process._SIGNING_CREDENTIAL_PATH", credential_path), patch.object(
                    AnalysisLaneService, "prepare",
                ), patch.object(loop, "add_signal_handler"), patch.object(loop, "remove_signal_handler"), patch(
                    "magnet_provider.provider_process.run_with_shutdown_drain", side_effect=submit_after_replacement,
                ), patch("magnet_provider.provider_process._read_regular_file", wraps=_read_regular_file) as reads:
                    self.assertEqual(await _run_provider(PRODUCT, config_path, maximum_shutdown_drain_seconds=330), 0)
                read_paths = [arguments.args[0] for arguments in reads.call_args_list]
                self.assertEqual(read_paths.count(credential_path), 1)
                self.assertEqual(read_paths.count(ca_path), 1)
                retained = queue.next_pending_handoff(outcome.api_origin, outcome.provider_ref)
                self.assertEqual(retained.outcome, outcome)
                self.assertEqual(retained.publication.credential_bytes, credential_bytes)
                self.assertEqual(retained.publication.ca_bytes, ca_bytes)
            finally:
                await inbox.close()
                queue.close()


class ProviderApiReadCheckTests(_ProviderProcessTestCase):
    async def test_one_read_uses_configured_api_owner_and_retires_without_activation(self):
        from magnet_provider.provider_process import _check_api

        product = _product()
        configured = _process_plan(drain_timeout=330)
        credential = _signing_credential()
        api = Mock(jobs=AsyncMock(), retire=AsyncMock())
        settings = Mock(identity=sentinel.identity, expected_topology="dev-local")
        with patch("magnet_provider.provider_process._load_startup_inputs", return_value=(configured, credential, b"credential")) as load, patch(
            "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
        ), patch("magnet_provider.provider_process._prepare_api_settings", return_value=settings) as prepare, patch(
            "magnet_provider.provider_process.ProviderAPI", return_value=api,
        ) as construct, patch("magnet_provider.provider_process.AnalysisLaneService.activate") as activate, patch(
            "magnet_provider.provider_process._publish_provider_hello",
        ) as hello, patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(await _check_api(product, Path("/unused"), maximum_shutdown_drain_seconds=330), 0)
        load.assert_called_once_with(product, Path("/unused"), maximum_shutdown_drain_seconds=330)
        prepare.assert_called_once_with(configured.shared, credential, sentinel.https)
        construct.assert_called_once_with(sentinel.identity, settings.http.new_transport.return_value, expected_topology="dev-local")
        api.jobs.assert_awaited_once_with(
            analysis_kind_ref=configured.lanes[0].implementation.identity.analysis_kind_ref,
            has_provider_execution_attempt=False, limit=1, cursor=None, owner=api,
        )
        api.retire.assert_awaited_once_with(owner=api)
        activate.assert_not_called()
        hello.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")

    async def test_read_failure_is_not_retried_and_still_retires_owner(self):
        from magnet_provider.provider_process import _check_api

        failure = RuntimeError("private-api-marker")
        api = Mock(jobs=AsyncMock(side_effect=failure), retire=AsyncMock())
        with patch("magnet_provider.provider_process._load_startup_inputs", return_value=(_process_plan(drain_timeout=330), _signing_credential(), b"credential")), patch(
            "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
        ), patch("magnet_provider.provider_process._prepare_api_settings"), patch(
            "magnet_provider.provider_process.ProviderAPI", return_value=api,
        ):
            with self.assertRaises(RuntimeError) as raised:
                await _check_api(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330)
        self.assertIs(raised.exception, failure)
        self.assertEqual(api.jobs.await_count, 1)
        api.retire.assert_awaited_once_with(owner=api)

    async def test_failed_retirement_prevents_success_after_a_successful_read(self):
        from magnet_provider.provider_process import _check_api

        failure = OSError(13, "private-retirement-marker")
        api = Mock(jobs=AsyncMock(), retire=AsyncMock(side_effect=failure))
        with patch("magnet_provider.provider_process._load_startup_inputs", return_value=(_process_plan(drain_timeout=330), _signing_credential(), b"credential")), patch(
            "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
        ), patch("magnet_provider.provider_process._prepare_api_settings"), patch(
            "magnet_provider.provider_process.ProviderAPI", return_value=api,
        ):
            with self.assertRaises(OSError) as raised:
                await _check_api(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330)
        self.assertIs(raised.exception, failure)
        self.assertEqual(api.jobs.await_count, 1)
        api.retire.assert_awaited_once_with(owner=api)

    async def test_cancellation_during_retirement_preserves_retirement_failure(self):
        from magnet_provider.provider_process import _check_api

        retiring = asyncio.Event()
        finish = asyncio.Event()
        failure = OSError(13, "private-retirement-marker")

        async def retire(**_options):
            retiring.set()
            await finish.wait()
            raise failure

        api = Mock(jobs=AsyncMock(), retire=AsyncMock(side_effect=retire))
        with patch("magnet_provider.provider_process._load_startup_inputs", return_value=(_process_plan(drain_timeout=330), _signing_credential(), b"credential")), patch(
            "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
        ), patch("magnet_provider.provider_process._prepare_api_settings"), patch(
            "magnet_provider.provider_process.ProviderAPI", return_value=api,
        ):
            task = asyncio.create_task(_check_api(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330))
            await retiring.wait()
            task.cancel()
            finish.set()
            with self.assertRaises(asyncio.CancelledError) as raised:
                await task
        self.assertIs(raised.exception.__context__, failure)
        api.retire.assert_awaited_once_with(owner=api)

    def test_command_uses_named_drain_bound(self):
        product = _product()
        with patch("magnet_provider.provider_process._check_api", new_callable=AsyncMock, return_value=0) as check, patch(
            "magnet_provider.provider_process._configure_process_logging",
        ):
            self.assertEqual(main(product, ["check-api", "/example/provider.toml", "--maximum-shutdown-drain-seconds", "123.5"]), 0)
        check.assert_awaited_once_with(product, Path("/example/provider.toml"), maximum_shutdown_drain_seconds=123.5)


class ProviderStartupInputTests(_ProviderProcessTestCase):
    def test_cuda_retry_refusal_reaches_operator_without_private_cause(self) -> None:
        from magnet_provider.runner_session import ScientificRetryRequiresCpu
        failure = ScientificRetryRequiresCpu()
        failure.__cause__ = OSError("private-cause-marker")
        with patch("magnet_provider.provider_process._run_provider", new_callable=AsyncMock, side_effect=failure), patch(
            "magnet_provider.provider_process._configure_process_logging"
        ), self.assertLogs("magnet_provider", logging.ERROR) as logs:
            self.assertEqual(main(PRODUCT, ["run", "/unused", "--maximum-shutdown-drain-seconds", "330"]), 2)
        self.assertIn("scientific retry requires a CPU runner", logs.output[-1])
        self.assertNotIn("private-cause-marker", logs.output[-1])

    def test_run_reports_invalid_retry_to_operator_before_effects(self) -> None:
        from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import parse_e01_binding_config_v2
        from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v2 import parse_binding_config_v2

        for model, filename, parse in (
            ("e_01_jvae_nmrexp", "e01.toml.example", parse_e01_binding_config_v2),
            ("e_02_ch_nmrexp", "e02.toml.example", parse_binding_config_v2),
        ):
            with self.subTest(model=model):
                path = Path("/reviewed-root/models") / model / "provider" / filename
                raw = path.read_bytes().replace(b"max_retries = 0", b"max_retries = 2")
                implementation = replace(_fixture_implementation(), prepare=lambda: parse(raw))
                spec = _lane_spec(implementation, _lane_policy(), implementation.prepare)
                configured = _process_plan(drain_timeout=330, spec=spec)
                with patch("magnet_provider.provider_process._load_startup_inputs", return_value=(configured, _signing_credential(), b"credential")), patch(
                    "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
                ), patch("magnet_provider.provider_process._prepare_api_settings"), patch(
                    "magnet_provider.analysis_lane_service._load_failure_policy", return_value=_FIXTURE_FAILURE_POLICY,
                ), patch("magnet_provider.provider_process.ProviderLifetime") as lifetime, patch(
                    "magnet_provider.provider_process.ProviderAPI",
                ) as api, patch("magnet_provider.provider_process._configure_process_logging"), self.assertLogs("magnet_provider", logging.ERROR) as logs:
                    self.assertEqual(main(PRODUCT, ["run", "/unused", "--maximum-shutdown-drain-seconds", "330"]), 2)
                lifetime.assert_not_called()
                api.assert_not_called()
                self.assertIn("max_retries", logs.output[-1])
                self.assertIn("must be the integer 0 or 1", logs.output[-1])

    async def test_invalid_retry_refuses_run_before_provider_effects(self) -> None:
        from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v2 import parse_e01_binding_config_v2
        from magnet_provider_bindings.e_02_ch_nmrexp.binding_config_v2 import parse_binding_config_v2

        for model, filename, parse in (
            ("e_01_jvae_nmrexp", "e01.toml.example", parse_e01_binding_config_v2),
            ("e_02_ch_nmrexp", "e02.toml.example", parse_binding_config_v2),
        ):
            with self.subTest(model=model):
                path = Path("/reviewed-root/models") / model / "provider" / filename
                raw = path.read_bytes().replace(b"max_retries = 0", b"max_retries = 2")
                implementation = replace(_fixture_implementation(), prepare=lambda: parse(raw))
                spec = _lane_spec(implementation, _lane_policy(), implementation.prepare)
                configured = _process_plan(drain_timeout=330, spec=spec)
                with patch("magnet_provider.provider_process._load_startup_inputs", return_value=(configured, _signing_credential(), b"credential")), patch(
                    "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
                ), patch("magnet_provider.provider_process._prepare_api_settings"), patch(
                    "magnet_provider.analysis_lane_service._load_failure_policy", return_value=_FIXTURE_FAILURE_POLICY,
                ), patch("magnet_provider.provider_process.ProviderLifetime") as lifetime, patch(
                    "magnet_provider.provider_process.ProviderAPI",
                ) as api, patch("magnet_provider.provider_process._publish_provider_hello") as hello:
                    with self.assertRaises(ScientificRetryPolicyError):
                        await _run_provider(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330)
                lifetime.assert_not_called()
                api.assert_not_called()
                hello.assert_not_called()

    def test_failed_retirement_diagnostic_reaches_final_renderer_after_later_cleanup(self) -> None:
        events = []
        api = _mock_hello_api(())
        api.retire.side_effect = (OSError(13, "private-retirement-marker"), None)
        reporting_failure = OSError(5, "private-reporting-marker")
        final_logging = ProviderEventLogging.load()
        spec = _process_plan(drain_timeout=330).lanes[0]

        async def run(*_arguments, **_options):
            loop = asyncio.get_running_loop()
            with _startup_patches(events, spec), patch.object(AnalysisLaneService, "prepare"), patch(
                "magnet_provider.provider_process.ProviderAPI", side_effect=_process_api_factory(events, hello=api),
            ), patch("magnet_provider.provider_process.run_with_shutdown_drain", return_value=0), patch.object(
                loop, "add_signal_handler",
            ), patch.object(loop, "remove_signal_handler", side_effect=lambda _signal: events.append("signal_remove")):
                with patch("magnet_provider.provider_process.asyncio.sleep", side_effect=_yield_cleanup_retry):
                    return await _run_provider(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330)

        with patch("magnet_provider.provider_process._run_provider", side_effect=run), patch(
            "magnet_provider.provider_process._configure_process_logging",
        ), patch("magnet_provider.provider_process.ProviderEventLogging.load", side_effect=(
            Mock(emit=Mock(side_effect=reporting_failure)), final_logging,
        )), self.assertLogs("magnet_provider", logging.ERROR) as logs:
            self.assertEqual(main(PRODUCT, ["run", "/unused", "--maximum-shutdown-drain-seconds", "330"]), 2)
        self.assertEqual(events[-2:], ["signal_remove", "signal_remove"])
        self.assertGreaterEqual(events.count("hello_retire"), 2)
        self.assertLess(events.index("hello_retire"), events.index("intake_retire"))
        self.assertIn('"errno": 13', logs.output[0])
        self.assertIn('"errno": 5', logs.output[0])
        self.assertNotIn("private-retirement-marker", logs.output[0])
        self.assertNotIn("private-reporting-marker", logs.output[0])

    def test_private_shared_chat_details_do_not_enter_command_diagnostics(self) -> None:
        marker = "unlabelled-private-startup-value"
        failure = ChatFailed("remote_error", marker, endpoint_error={"message": marker, "param": marker})
        for command, operation in (("run", "_run_provider"), ("validate-startup", "_validate_startup")):
            with self.subTest(command=command), patch(
                f"magnet_provider.provider_process.{operation}", new_callable=AsyncMock, side_effect=failure,
            ), patch("magnet_provider.provider_process._configure_process_logging"), self.assertLogs("magnet_provider", logging.ERROR) as logs:
                self.assertEqual(main(PRODUCT, [command, "/unused", "--maximum-shutdown-drain-seconds", "330"]), 2)
            self.assertIn("ChatFailed", logs.output[0])
            self.assertNotIn(marker, logs.output[0])

    def test_hello_diagnostic_failure_reaches_final_renderer_with_original_api_facts(self) -> None:
        marker = "private-hello-reporting-marker"
        failure = _hello_failure(400)
        failure.response = HttpResponse(400, ((b"x-request-id", b"request:hello-test"),), marker.encode())
        api = _mock_hello_api((failure,))
        reporting_failure = OSError(5, marker)
        final_logging = ProviderEventLogging.load()
        def emit(event):
            if type(event) is _events.ProviderOperationsFailed:
                raise reporting_failure
            final_logging.emit(event)

        events = []
        spec = _process_plan(drain_timeout=330).lanes[0]

        async def park_lane(_service, _pace, **arguments):
            await arguments["status_board"].stop_event.wait()
            return 0

        async def run(*_arguments, **_options):
            loop = asyncio.get_running_loop()
            with _startup_patches(events, spec), patch.object(AnalysisLaneService, "prepare"), patch(
                "magnet_provider.provider_process.ProviderAPI", side_effect=_process_api_factory(events, hello=api),
            ), patch.object(AnalysisLaneService, "run", park_lane), patch.object(
                loop, "add_signal_handler",
            ), patch.object(loop, "remove_signal_handler", side_effect=lambda _signal: events.append("signal_remove")):
                return await _run_provider(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330)

        with patch("magnet_provider.provider_process._run_provider", side_effect=run), patch(
            "magnet_provider.provider_process._configure_process_logging",
        ), patch("magnet_provider.provider_process.ProviderEventLogging.load",
            return_value=Mock(emit=Mock(side_effect=emit)),
        ), self.assertLogs("magnet_provider", logging.ERROR) as logs:
            self.assertEqual(main(PRODUCT, ["run", "/unused", "--maximum-shutdown-drain-seconds", "330"]), 2)
        self.assertIs(reporting_failure.__context__, failure)
        self.assertEqual(events, ["hello_retire", "hello_retire", "intake_retire", "signal_remove", "signal_remove"])
        self.assertIn("OSError", logs.output[-1])
        self.assertIn("ApiFailure", logs.output[-1])
        self.assertIn("request:hello-test", logs.output[-1])
        self.assertNotIn(marker, logs.output[-1])

    def test_shared_credential_key_failure_is_safe_in_both_command_renderers(self):
        marker = "private-key-input-marker"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "provider.toml"
            config.write_text(_CONFIG)
            document = json.loads(_credential(Ed25519PrivateKey.generate()))
            document["private_key_pkcs8_pem"] = marker
            credential = root / "signing.json"
            credential.write_bytes(canonical_json_bytes(document) + b"\n")
            for command in ("run", "validate-startup"):
                with self.subTest(command=command), patch(
                    "magnet_provider.provider_process._SIGNING_CREDENTIAL_PATH", credential,
                ), patch(
                    "magnet_provider.provider_process._configure_process_logging",
                ), patch(
                    "magnet_provider.provider_process.ProviderAPI",
                ) as open_http, self.assertLogs("magnet_provider", level="ERROR") as logs:
                    self.assertEqual(main(PRODUCT, [command, str(config), "--maximum-shutdown-drain-seconds", "330"]), 2)
                open_http.assert_not_called()
                _level, fields = _logged_event(logs.records[0])
                self.assertEqual(fields["error.stage"], "signing_credential")
                self.assertIn("signing credential", fields["error.detail"])
                self.assertIn("PEM", fields["error.detail"])
                self.assertNotIn(marker, "\n".join(logs.output))
                self.assertNotIn(temporary, "\n".join(logs.output))

    def test_hello_failures_reach_both_command_renderers_with_owner_and_facts(self) -> None:
        """A failing offering must be identifiable without copying its private contents."""

        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / 'first.md', Path(directory) / 'second.md'
            first.write_text('First offering', encoding='utf-8')
            product = _product_with_hello_descriptions((first, second))
            configured = _multi_implementation_plan(product)
            cases = (
                (b'x' * 1337, ('1337', '1024', 'characters')),
                (b'private-offering\xff', ('UTF-8',)),
                (None, ('could not be read',)),
            )

            async def prepare(*_args, **_kwargs):
                _read_configured_hello_offerings(configured)

            for raw, facts in cases:
                if raw is None:
                    second.unlink(missing_ok=True)
                else:
                    second.write_bytes(raw)
                for command, operation in (('run', '_run_provider'), ('validate-startup', '_validate_startup')):
                    with self.subTest(command=command, facts=facts), patch(
                        f'magnet_provider.provider_process.{operation}', side_effect=prepare,
                    ), patch('magnet_provider.provider_process._configure_process_logging'), self.assertLogs('magnet_provider', level='ERROR') as logs:
                        self.assertEqual(main(product, [command, '/unused', '--maximum-shutdown-drain-seconds', '330']), 2)
                    _level, fields = _logged_event(logs.records[0])
                    self.assertEqual(fields['error.stage'], 'provider_hello')
                    self.assertEqual(fields['error.identity.implementation_ref'], product.implementations[1].identity.implementation_ref)
                    self.assertEqual(fields['error.identity.analysis_kind_ref'], product.implementations[1].identity.analysis_kind_ref)
                    for fact in facts:
                        self.assertIn(fact, fields['error.detail'])
                    self.assertNotIn('private-offering', logs.output[0])
                    self.assertNotIn(directory, logs.output[0])

    def test_tls_failures_distinguish_encoding_certificate_and_file_limits(self) -> None:
        """These defects need different repairs and must not become one invalid-CA label."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'private-certificate.pem'
            config = replace(_process_plan(drain_timeout=330).shared, server_a_tls_ca_certificate_path=path)
            for contents, fact in ((b'private\xff', 'ASCII'), (b'private-certificate', 'OpenSSL'), (b'x' * 1048577, '1048576-byte')):
                with self.subTest(fact=fact):
                    path.write_bytes(contents)
                    with self.assertRaises(_StartupValidationError) as raised:
                        _load_server_https_settings(config)
                    self.assertEqual(raised.exception.stage, 'server_a_tls_trust')
                    self.assertIn(fact, raised.exception.detail)
                    self.assertNotIn('private', raised.exception.detail)
                    self.assertNotIn(directory, raised.exception.detail)

    def test_g01_deployment_example_uses_actual_product_policy(self) -> None:
        """Validate the scaffold through G01 policy without activating a runtime."""
        product = runpy.run_path(
            "/reviewed-root/products/g01_local/provider/magnet_provider_products/g01_local/__init__.py"
        )["PRODUCT"]
        raw = Path("/reviewed-root/products/g01_local/provider.toml.example").read_bytes()
        configured = product.configure(runtime_policy_for_example(raw))
        self.assertEqual(configured.product_id, "g01_local")
        self.assertEqual(configured.signing_identity.provider_ref, "provider:fixture")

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
            ("healthcheck", "degraded:hello", 0, None),
            ("status", "degraded:hello", 0, "degraded:hello"),
            ("healthcheck", "unready:processor", 1, None),
            ("status", "unready:processor", 0, "unready:processor"),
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
                preparation_stage="endpoint_specs",
                detail="invalid_configuration",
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
        self.assertIn("provider configuration", result.stderr)
        self.assertIn("could not be read", result.stderr)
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
                side_effect=_binding_config_bytes,
            ), patch.object(
                e01_binding,
                "_INTERPRETER_CONFIG_PATH",
                interpreter_directory,
            ), patch.object(
                e02_binding,
                "_INTERPRETER_CONFIG_PATH",
                interpreter_directory,
            ), patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.binding._endpoint_specs",
                wraps=e01_binding._endpoint_specs,
            ) as prepare_e01_activation, patch(
                "magnet_provider_bindings.e_02_ch_nmrexp.binding._endpoint_specs",
                wraps=e02_binding._endpoint_specs,
            ) as prepare_e02_activation, patch.object(
                e01_binding,
                "OpenAIChatGenerationRuntime",
            ) as construct_e01_runtime, patch.object(
                e02_binding,
                "OpenAIChatGenerationRuntime",
            ) as construct_e02_runtime, patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.binding."
                "E01UnixRunnerBackend"
            ) as construct_e01_backend, patch(
                "magnet_provider_bindings.e_02_ch_nmrexp.binding."
                "UnixRunnerBackend"
            ) as construct_e02_backend, patch(
                "magnet_provider_bindings.e_01_jvae_nmrexp.binding."
                "bind_openai_chat_endpoints"
            ) as bind_e01_endpoints, patch(
                "magnet_provider_bindings.e_02_ch_nmrexp.binding."
                "bind_openai_chat_endpoints"
            ) as bind_e02_endpoints, patch(
                "magnet_provider.provider_process.ProviderAPI"
            ) as construct_api:
                with self.assertLogs("magnet_provider", logging.INFO) as logs:
                    exit_code = await _validate_startup(
                        PRODUCT,
                        config_path,
                        maximum_shutdown_drain_seconds=330,
                    )

        self.assertEqual(exit_code, 0)
        prepare_e01_activation.assert_called_once_with(
            e01_binding.parse_e01_binding_config_v2(
                _binding_config_bytes(Path("e01.toml")),
            ).interpreter.call_policy,
        )
        prepare_e02_activation.assert_called_once_with(
            e02_binding.parse_binding_config_v2(
                _binding_config_bytes(Path("e02.toml")),
            ).interpreter.call_policy,
        )
        construct_e01_runtime.assert_not_called()
        construct_e02_runtime.assert_not_called()
        construct_e01_backend.assert_not_called()
        construct_e02_backend.assert_not_called()
        bind_e01_endpoints.assert_not_called()
        bind_e02_endpoints.assert_not_called()
        construct_api.assert_not_called()
        self.assertEqual(
            [_logged_event(record) for record in logs.records],
            [
                (
                    "INFO",
                    {
                        "provider_event": "startup_validated",
                        "product_id": "default",
                        "config_schema_id": (
                            "magnet.provider.process.config.v1-7"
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
            return_value=(config, credential, b"credential"),
        ), patch(
            "magnet_provider.provider_process._load_server_https_settings",
            side_effect=record("tls", (ssl.create_default_context(), None)),
        ), patch(
            "magnet_provider.provider_process._prepare_api_settings",
            side_effect=record("api", object()),
        ), patch(
            "magnet_provider.provider_process._read_configured_hello_offerings",
            side_effect=record("hello", ()),
        ), patch(
            "magnet_provider.provider_process.validate_analysis_lane_startup",
            side_effect=record("implementation", None),
        ):
            result = await _validate_startup(
                _product(), Path("/unused"), maximum_shutdown_drain_seconds=330
            )

        self.assertEqual(result, 0)
        self.assertEqual(events[:2], ["tls", "api"])
        self.assertCountEqual(events[2:], ["hello", "implementation"])

    def test_escaped_command_failures_identify_type_and_location_not_private_values(self) -> None:
        """CLI failures must remain diagnosable without printing their inputs."""

        error = RuntimeError("unlabelled-private-startup-value")
        cause_type = type("E" * 128, (RuntimeError,), {})
        for _ in range(16):
            try:
                raise cause_type("private cause")
            except RuntimeError as cause:
                cause.__cause__ = error.__cause__
                error.__cause__ = cause
        for command, operation, event in (
            ("run", "_run_provider", "process_failed"),
            ("validate-startup", "_validate_startup", "startup_validation_failed"),
            ("check-api", "_check_api", "startup_validation_failed"),
        ):
            arguments = [command, "/private/provider.toml", "--maximum-shutdown-drain-seconds", "330"]
            with self.subTest(command=command), patch(
                f"magnet_provider.provider_process.{operation}", new_callable=AsyncMock,
                side_effect=error,
            ), patch("magnet_provider.provider_process._configure_process_logging"), self.assertLogs("magnet_provider", level="ERROR") as logs:
                self.assertEqual(main(_product(), arguments), 2)
            _level, fields = _logged_event(logs.records[0])
            self.assertEqual(fields["provider_event"], event)
            self.assertEqual(fields["error.stage"], "unexpected_exception")
            self.assertIn('"exception_type": "RuntimeError"', fields["error.detail"])
            self.assertIn('"line":', fields["error.detail"])
            self.assertIn('"function":', fields["error.detail"])
            self.assertLessEqual(len(fields["error.detail"].encode("utf-8")), 4096)
            self.assertNotIn("unlabelled-private", logs.output[0])
            self.assertNotIn("/private/provider.toml", logs.output[0])

    def test_cancelled_operation_with_independent_failure_is_rendered_privately(self) -> None:
        failure = BaseExceptionGroup(
            'stopping', (asyncio.CancelledError(), RuntimeError('private-job-data')),
        )
        arguments = ['run', '/private/provider.toml', '--maximum-shutdown-drain-seconds', '330']
        with patch('magnet_provider.provider_process._run_provider', new_callable=AsyncMock,
                   side_effect=failure), patch('magnet_provider.provider_process._configure_process_logging'), \
                self.assertLogs('magnet_provider', level='ERROR') as logs:
            self.assertEqual(main(_product(), arguments), 2)
        _level, fields = _logged_event(logs.records[0])
        self.assertEqual(fields['error.stage'], 'unexpected_exception')
        self.assertIn('RuntimeError', fields['error.detail'])
        self.assertNotIn('private-job-data', logs.output[0])
        self.assertNotIn('/private/provider.toml', logs.output[0])

    def test_grouped_interrupt_and_independent_failure_are_rendered_privately(self) -> None:
        failure = BaseExceptionGroup('private-group', (
            KeyboardInterrupt('private-interrupt'), RuntimeError('private-failure'),
        ))
        arguments = ['run', '/private/provider.toml', '--maximum-shutdown-drain-seconds', '330']
        with patch('magnet_provider.provider_process._run_provider', new_callable=AsyncMock,
                   side_effect=failure), patch('magnet_provider.provider_process._configure_process_logging'), \
                self.assertLogs('magnet_provider', level='ERROR') as logs:
            self.assertEqual(main(_product(), arguments), 2)
        _level, fields = _logged_event(logs.records[0])
        self.assertEqual(fields['error.stage'], 'unexpected_exception')
        self.assertIn('KeyboardInterrupt', fields['error.detail'])
        self.assertIn('RuntimeError', fields['error.detail'])
        self.assertNotIn('private-', logs.output[0])

    def test_grouped_cancellation_alone_is_not_converted_to_failure(self) -> None:
        cancellation = BaseExceptionGroup('stopping', (asyncio.CancelledError(),))
        arguments = ['run', '/unused', '--maximum-shutdown-drain-seconds', '330']
        with patch('magnet_provider.provider_process._run_provider', new_callable=AsyncMock,
                   side_effect=cancellation), patch('magnet_provider.provider_process._configure_process_logging'):
            with self.assertRaises(BaseExceptionGroup) as raised:
                main(_product(), arguments)
        self.assertIs(raised.exception, cancellation)

    def test_config_shape_errors_remain_bounded(self) -> None:
        without_observation_policy = _CONFIG.replace(
            "[implementations.e01.attempt_observation]\n"
            "maximum_gap_seconds = 90\n\n",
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
                    signing_identity=_SIGNING_IDENTITY,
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

    def test_startup_rejects_a_credential_for_another_configured_identity(
        self,
    ) -> None:
        credentials = (
            ProviderCredential(
                profile="run",
                provider_ref="provider:other",
                credential_ref="credential:run-other-ed25519",
                private_key=Ed25519PrivateKey.generate(),
            ),
            ProviderCredential(
                profile=_SIGNING_IDENTITY.profile,
                provider_ref=_SIGNING_IDENTITY.provider_ref,
                credential_ref="credential:run-other-ed25519",
                private_key=Ed25519PrivateKey.generate(),
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.toml"
            path.write_text(_CONFIG, encoding="utf-8")
            for credential in credentials:
                with self.subTest(credential_ref=credential.credential_ref):
                    with patch(
                        "magnet_provider.provider_process._load_signing_credential",
                        return_value=(credential, b"credential"),
                    ), self.assertRaises(_StartupValidationError) as raised:
                        _load_startup_inputs(
                            PRODUCT,
                            path,
                            maximum_shutdown_drain_seconds=330,
                        )
                    self.assertEqual(raised.exception.stage, "signing_identity")
                    self.assertEqual(
                        raised.exception.detail,
                        "mounted signing credential identity does not match provider "
                        "configuration",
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
            (LocalInputFailureReason.TOO_LARGE, "16-byte limit"),
            (LocalInputFailureReason.UNREADABLE, "could not be read"),
            (LocalInputFailureReason.NOT_REGULAR, "not a regular file"),
        )
        for reason, message in cases:
            with self.subTest(reason=reason.value), patch(
                "magnet_provider.provider_process.read_bounded_regular_file",
                side_effect=LocalInputSnapshotError(reason),
            ):
                with self.assertRaisesRegex(ValueError, message):
                    _read_regular_file(Path("unused"), maximum_bytes=16)

    def test_server_a_local_trust_fails_at_its_startup_boundary(self) -> None:
        config = replace(
            _process_plan(drain_timeout=330).shared,
            server_a_tls_ca_certificate_path=Path("/missing/local-ca.crt"),
        )

        with self.assertRaises(_StartupValidationError) as raised:
            _load_server_https_settings(config)

        self.assertEqual(raised.exception.stage, "server_a_tls_trust")

    def test_server_a_origin_is_admitted_by_shared_api_settings(self) -> None:
        config = replace(
            _process_plan(drain_timeout=330).shared,
            server_a_origin="http://api.example.test",
        )
        with self.assertRaises(ValueError):
            _prepare_api_settings(config, _signing_credential(), _load_server_https_settings(config)[0])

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
                signing_identity=_SIGNING_IDENTITY,
                shared=_shared_policy(drain_timeout=13),
                implementation_policies=(
                    ("e01", _lane_policy()),
                    ("e02", _lane_policy()),
                ),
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
            expected_implementation_refs=("e01", "e02"),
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
            path.write_bytes(
                _credential(
                    first_key,
                    provider_ref="provider:magnet-pa-a",
                    credential_ref="credential:run-magnet-pa-a-ed25519",
                )
            )
            parsed, original = _load_signing_credential(path)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(parsed.profile, "run")
            self.assertEqual(parsed.provider_ref, "provider:magnet-pa-a")
            self.assertEqual(
                parsed.credential_ref,
                "credential:run-magnet-pa-a-ed25519",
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
                _credential(
                    first_key,
                    public_key=Ed25519PrivateKey.generate(),
                    provider_ref="provider:magnet-pa-a",
                    credential_ref="credential:run-magnet-pa-a-ed25519",
                )
            )
            with self.assertRaisesRegex(ValueError, "do not match"):
                _load_signing_credential(path)


class ProviderProcessOwnershipTests(_ProviderProcessTestCase):
    async def test_cancellation_remains_primary_when_hello_retirement_and_reporting_fail(self) -> None:
        for when in ("before_cleanup", "during_cleanup"):
            with self.subTest(when=when):
                events = []
                retiring, release = asyncio.Event(), asyncio.Event()
                api = _mock_hello_api(())

                retirement_calls = 0

                async def retire(**_owner):
                    nonlocal retirement_calls
                    retirement_calls += 1
                    retiring.set()
                    await release.wait()
                    if retirement_calls == 1:
                        raise OSError(13, "private-retirement-marker")

                api.retire.side_effect = retire
                interruption = asyncio.CancelledError("original-caller-cancellation")
                outcome = AsyncMock(side_effect=interruption) if when == "before_cleanup" else AsyncMock(return_value=0)
                loop = asyncio.get_running_loop()
                with _startup_patches(events, _process_plan(drain_timeout=330).lanes[0]), patch.object(AnalysisLaneService, "prepare"), patch(
                    "magnet_provider.provider_process.ProviderAPI", side_effect=_process_api_factory(events, hello=api),
                ), patch("magnet_provider.provider_process.run_with_shutdown_drain", outcome), patch(
                    "magnet_provider.provider_process.ProviderEventLogging.load",
                    return_value=Mock(emit=Mock(side_effect=OSError(5, "private-reporting-marker"))),
                ), patch.object(loop, "add_signal_handler"), patch.object(
                    loop, "remove_signal_handler", side_effect=lambda _signal: events.append("signal_remove"),
                ), patch("magnet_provider.provider_process.asyncio.sleep", side_effect=_yield_cleanup_retry):
                    task = asyncio.create_task(_run_provider(_product(), Path("/unused"), maximum_shutdown_drain_seconds=330))
                    await asyncio.wait_for(retiring.wait(), 1)
                    if when == "during_cleanup":
                        task.cancel("original-caller-cancellation")
                        await asyncio.sleep(0)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError) as raised:
                        await task
                self.assertTrue(task.cancelled())
                if when == "before_cleanup":
                    self.assertIs(raised.exception, interruption)
                self.assertEqual(raised.exception.args, ("original-caller-cancellation",))
                self.assertEqual(events[-2:], ["signal_remove", "signal_remove"])
                self.assertGreaterEqual(retirement_calls, 2)
                self.assertLess(events.index("hello_retire"), events.index("intake_retire"))
                evidence = core_failure_diagnostic(raised.exception)
                self.assertIn('"errno": 13', evidence)
                self.assertIn('"errno": 5', evidence)
                self.assertNotIn("private-retirement-marker", evidence)
                self.assertNotIn("private-reporting-marker", evidence)

    async def test_feed_refusals_preserve_provider_runner_and_independent_hello_until_recovery_or_stop(self) -> None:
        scenarios = (
            ("recover", (503, 429, 503, 401, 403, "success", 401, "success"), [5, 150, 20, 40, 60, 5, 5, 5]),
            ("persistent", (401,) * 8, [5, 10, 20, 40, 60, 60, 60, 60]),
        )
        for name, script, expected_waits in scenarios:
            with self.subTest(name=name):
                owner_socket, runner_socket = socket.socketpair()
                runner_socket.setblocking(False)
                runtime = _ready_runtime()
                runtime.aclose.side_effect = owner_socket.close
                effects = []
                spec = _configured_lane_with_runtime_events(runtime, effects)
                configured = _process_plan(drain_timeout=330, spec=spec)
                configured = replace(configured, shared=replace(configured.shared, hello_publication_interval_seconds=1000))
                credential = _signing_credential()
                hello = (AnalysisOffering("fixture_analysis", "Fixture prediction"),)
                steps = iter(script)
                captured = []
                waits = []
                statuses = []
                first_pause = asyncio.Event()
                second_hello = asyncio.Event()
                settled = asyncio.Event()
                hellos = 0
                last_step = None

                async def handle(request):
                    nonlocal hellos, last_step
                    if request.url.path == "/provider/v1/hello":
                        hellos += 1
                        if hellos == 2:
                            second_hello.set()
                        return _feed_recovery_response(200, {"schema_id": "nmr.provider.hello_response.v1",
                            "provider_ref": credential.provider_ref, "accepted_at": "2026-07-29T00:00:00Z"})
                    self.assertEqual(request.method, "GET")
                    self.assertEqual(request.url.path, "/provider/v1/jobs")
                    self.assertEqual(request.url.params["has_provider_execution_attempt"], "false")
                    captured.append(request)
                    last_step = next(steps)
                    if last_step == "success":
                        return _feed_recovery_response(200, {"schema_id": "nmr.provider.jobs.list.response.v1",
                            "analysis_kind_ref": "fixture_analysis", "has_provider_execution_attempt": request.url.params["has_provider_execution_attempt"] == "true",
                            "jobs": [], "next_cursor": None})
                    if last_step in (401, 403):
                        code = "authentication_failed" if last_step == 401 else "authorization_denied"
                        kind = "authentication-failed" if last_step == 401 else "authorization-denied"
                        return _feed_recovery_response(last_step, {"type": "urn:nmr-api:problem:" + kind,
                            "title": "Request authentication failed" if last_step == 401 else "Authorization denied",
                            "status": last_step, "code": code, "detail": "The signed read was refused.",
                            "request_id": "request:test", "instance": "urn:nmr-api:request:request%3Atest"},
                            {"content-type": "application/problem+json", "x-request-id": "request:test"})
                    return _feed_recovery_response(last_step, {}, {"retry-after": "120"} if last_step == 429 else {})

                async def pace(stop, interval):
                    if stop.is_set():
                        return True
                    if interval == 1000:
                        if hellos == 1:
                            await first_pause.wait()
                            return False
                        await stop.wait()
                        return True
                    waits.append(interval)
                    self.assertEqual(statuses[-1], "ready" if last_step == "success" else "unready:server_a")
                    self.assertFalse(operation.done())
                    runtime.aclose.assert_not_awaited()
                    with self.assertRaises(BlockingIOError):
                        runner_socket.recv(1)
                    first_pause.set()
                    await second_hello.wait()
                    if len(waits) == len(expected_waits):
                        settled.set()
                        await stop.wait()
                        return True
                    await asyncio.sleep(0)
                    return False

                signals = []
                loop = asyncio.get_running_loop()
                with tempfile.TemporaryDirectory() as temporary, _process_patches_with_status(
                    _load_startup_inputs=Mock(return_value=(configured, credential, b"credential")),
                    ProviderAPI=Mock(side_effect=lambda identity, _transport, *, expected_topology: ProviderAPI(
                        identity, _HelloTransport(handle), expected_topology=expected_topology,
                    )),
                    _read_configured_hello_offerings=Mock(return_value=hello),
                    _load_failure_policy=Mock(return_value=_FIXTURE_FAILURE_POLICY),
                    _construct_run_authority=Mock(return_value=_fixture_authority(spec.implementation)),
                    paced_wait=pace,
                ), patch("magnet_provider.provider_status._replace_status", side_effect=lambda _path, value: statuses.append(value)), patch.object(
                    loop, "add_signal_handler", side_effect=lambda _signal, callback: signals.append(callback)
                ), patch.object(loop, "remove_signal_handler"), self.assertLogs("magnet_provider", logging.INFO) as logs:
                    operation = asyncio.create_task(_run_provider(_product(spec.implementation), Path("/unused"),
                        maximum_shutdown_drain_seconds=330))
                    try:
                        await asyncio.wait_for(settled.wait(), 2)
                        self.assertEqual(waits, expected_waits)
                        self.assertEqual(len(captured), len(script))
                        await asyncio.sleep(0.01)
                        self.assertEqual(len(captured), len(script))
                        self.assertEqual(effects.count("construct"), 1)
                        self.assertEqual(effects.count("activate"), 1)
                        runtime.aclose.assert_not_awaited()
                    finally:
                        if signals:
                            signals[0]()
                        await asyncio.wait_for(operation, 2)
                        runner_socket.close()
                    self.assertEqual(operation.result(), 0)
                    runtime.aclose.assert_awaited_once_with()
                    self.assertEqual(owner_socket.fileno(), -1)
                    recovered = [r for r in logs.records if "provider_event='job_feed_recovered'" in r.getMessage()]
                    self.assertEqual(len(recovered), 2 if name == "recover" else 0)
                    self.assertFalse(any("fatal_run" in r.getMessage() for r in logs.records))
                    parameters = [parse_structured_field(r.headers["signature-input"].encode("ascii"), tltype="dictionary").popitem()[1][1] for r in captured]
                    self.assertEqual(len({p["nonce"] for p in parameters}), len(captured))
                    self.assertTrue(all(p["keyid"] == credential.credential_ref for p in parameters))

    async def test_hello_rejection_preserves_a_faster_configured_cadence(self) -> None:
        configured = _multi_implementation_plan(_multi_implementation_product())
        configured = replace(configured, shared=replace(
            configured.shared, hello_publication_interval_seconds=0.5,
        ))
        stop = asyncio.Event()
        pace = AsyncMock(return_value=True)
        with patch("magnet_provider.provider_process._read_configured_hello_offerings", return_value=sentinel.hello), self.assertLogs("magnet_provider", logging.WARNING) as logs:
            result = await _publish_provider_hello(
                pace, configured=configured,
                provider_ref=_SIGNING_IDENTITY.provider_ref,
                hello_api=_mock_hello_api((_hello_failure(404, "resource_not_found"),)),
                stop_event=stop, status_board=Mock(),
            )
        self.assertEqual(result, 0)
        pace.assert_awaited_once_with(stop, 0.5)
        self.assertIn("retry_interval_seconds='0.5'", logs.records[0].getMessage())

    async def test_hello_retry_after_is_a_floor_for_only_the_current_failure(self) -> None:
        configured = _multi_implementation_plan(_multi_implementation_product())
        failure = _hello_failure(429)
        failure.response = HttpResponse(429, ((b"retry-after", b"120"),), b"")
        client = _mock_hello_api((
            failure, HelloAccepted(_SIGNING_IDENTITY.provider_ref, datetime(2026, 7, 29, tzinfo=UTC)),
        ))
        client.can_refresh_hello = lambda current: current is failure
        pace = AsyncMock(side_effect=(False, True))
        stop = asyncio.Event()
        with patch("magnet_provider.provider_process._read_configured_hello_offerings", return_value=()):
            await _publish_provider_hello(
                pace, configured=configured, provider_ref=_SIGNING_IDENTITY.provider_ref,
                hello_api=client, stop_event=stop, status_board=Mock(),
            )
        self.assertEqual(pace.await_args_list, [call(stop, 150), call(stop, 60)])
        client.retire.assert_awaited_once_with(owner=client)

    async def test_rejected_hello_reports_the_server_retry_floor(self) -> None:
        configured = _multi_implementation_plan(_multi_implementation_product())
        failure = _hello_failure(404, "resource_not_found")
        failure.response = HttpResponse(404, ((b"retry-after", b"120"),), b"")
        pace = AsyncMock(return_value=True)
        stop = asyncio.Event()
        with patch("magnet_provider.provider_process._read_configured_hello_offerings", return_value=()), \
                self.assertLogs("magnet_provider", logging.INFO) as logs:
            await _publish_provider_hello(
                pace, configured=configured, provider_ref=_SIGNING_IDENTITY.provider_ref,
                hello_api=_mock_hello_api((failure,)), stop_event=stop, status_board=Mock(),
            )
        pace.assert_awaited_once_with(stop, 150)
        event = next(record.getMessage() for record in logs.records if "provider_hello_rejected" in record.getMessage())
        self.assertIn("minimum_delay_seconds='120.0'", event)

    async def test_rejected_hello_retries_complete_latest_snapshot_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            paths = (Path(temporary) / "first.md", Path(temporary) / "second.md")
            for path in paths:
                path.write_text("original offering", encoding="utf-8")
            configured = _multi_implementation_plan(_product_with_hello_descriptions(paths))
            configured = replace(configured, shared=replace(
                configured.shared, hello_publication_interval_seconds=3600,
            ))
            board = ProviderStatusBoard(
                Path(temporary) / "status",
                tuple(lane.implementation.identity.implementation_ref for lane in configured.lanes),
                asyncio.Event(),
            )
            for ref in board.implementation_refs:
                board.set_processor_ready(ref, True)
                board.set_feed_available(ref, True)
            client = _mock_hello_api((
                _hello_failure(404, "resource_not_found"), _hello_failure(503),
                HelloAccepted(_SIGNING_IDENTITY.provider_ref, datetime(2026, 7, 29, tzinfo=UTC)),
            ))
            intervals = []
            statuses = []

            async def pace(stop, interval):
                intervals.append(interval)
                statuses.append(board.path.read_text().strip())
                for path in paths:
                    path.write_text("latest offering", encoding="utf-8")
                return len(intervals) == 3

            with self.assertLogs("magnet_provider", logging.INFO) as logs:
                result = await _publish_provider_hello(
                    pace, configured=configured,
                    provider_ref=_SIGNING_IDENTITY.provider_ref,
                    hello_api=client, stop_event=board.stop_event,
                    status_board=board,
                )
            self.assertEqual(result, 0)
            self.assertEqual(intervals, [60, 60, 3600])
            self.assertEqual(statuses, ["degraded:hello", "degraded:hello", "ready"])
            self.assertEqual([
                _hello_descriptions(call.kwargs["analysis_offerings"])
                for call in client.publish_hello.await_args_list
            ], [["original offering"] * 2, ["latest offering"] * 2, ["latest offering"] * 2])
            self.assertEqual(logs.records[0].levelname, "WARNING")
            self.assertIn("resource_not_found", logs.records[0].getMessage())
            self.assertNotIn("original offering", logs.records[0].getMessage())

    async def test_rejected_hello_does_not_cancel_lifecycle_lane_work(self) -> None:
        configured = _multi_implementation_plan(_multi_implementation_product())
        rejected = asyncio.Event()
        completed = []
        services = []
        with tempfile.TemporaryDirectory() as temporary:
            board = ProviderStatusBoard(Path(temporary) / "status", ("first", "second"), asyncio.Event())

            async def publish(**_snapshot):
                rejected.set()
                raise _hello_failure(404, "resource_not_found")

            async def pace(stop, _interval):
                await stop.wait()
                return True

            for name in board.implementation_refs:
                async def serve(_pace, *, status_board, name=name, **_arguments):
                    await rejected.wait()
                    completed.append(name)
                    status_board.set_processor_ready(name, True)
                    status_board.set_feed_available(name, True)
                    if len(completed) == 2:
                        status_board.stop_event.set()
                    await status_board.stop_event.wait()
                    return 0
                services.append(Mock(identity=SimpleNamespace(implementation_ref=name), run=AsyncMock(side_effect=serve)))
            client = _mock_hello_api(())
            client.publish_hello.side_effect = publish
            with _process_patches_with_status(), patch(
                "magnet_provider.provider_process._read_configured_hello_offerings",
                return_value=sentinel.complete_hello,
            ), self.assertLogs("magnet_provider", logging.WARNING):
                result = await asyncio.wait_for(run_process_operations(
                    pace,
                    operations=(
                        ("hello", lambda supplied_pace: _publish_provider_hello(
                            supplied_pace, configured=configured,
                            provider_ref=_SIGNING_IDENTITY.provider_ref,
                            hello_api=client, stop_event=board.stop_event,
                            status_board=board,
                        )),
                        ("lifecycle", lambda supplied_pace: _run_provider_lifecycle(
                            supplied_pace, configured=configured,
                            new_attempt_api=sentinel.new_attempt_api,
                            new_delivery_client=sentinel.new_delivery_client,
                            claims=_live_claims(),
                            credential=_signing_credential(),
                            lane_resources=tuple((service, _mock_hello_api(())) for service in services), status_board=board,
                            forced_shutdown=asyncio.Event(),
                        )),
                    ), stop_event=board.stop_event,
                ), timeout=1)
            self.assertEqual(result, 0)
            self.assertCountEqual(completed, ["first", "second"])
            for service in services:
                service.run.assert_awaited_once()

    async def test_invalid_hello_receipt_still_fails_explicitly(self) -> None:
        configured = _multi_implementation_plan(_multi_implementation_product())
        client = _mock_hello_api((_hello_failure(200),))
        with patch("magnet_provider.provider_process._read_configured_hello_offerings", return_value=sentinel.hello):
            with self.assertRaises(ApiFailure):
                await _publish_provider_hello(
                    AsyncMock(), configured=configured,
                    provider_ref=_SIGNING_IDENTITY.provider_ref, hello_api=client,
                    stop_event=asyncio.Event(), status_board=Mock(),
                )

    async def test_hello_failure_renders_correlation_without_private_response_or_cause(self) -> None:
        marker = "private-hello-response-and-cause-marker"
        failure = _hello_failure(400)
        failure.response = HttpResponse(400, ((b"x-request-id", b"request:hello-test"),), marker.encode())
        failure.cause = ValueError(marker)
        client = _mock_hello_api((failure,))
        with patch("magnet_provider.provider_process._read_configured_hello_offerings", return_value=()), self.assertLogs("magnet_provider", logging.ERROR) as logs:
            with self.assertRaises(ApiFailure) as raised:
                await _publish_provider_hello(
                    AsyncMock(), configured=_multi_implementation_plan(_multi_implementation_product()),
                    provider_ref=_SIGNING_IDENTITY.provider_ref, hello_api=client,
                    stop_event=asyncio.Event(), status_board=Mock(),
                )
        self.assertIs(raised.exception, failure)
        client.retire.assert_awaited_once_with(owner=client)
        message = logs.records[0].getMessage()
        self.assertIn("400", message)
        self.assertIn("request:hello-test", message)
        self.assertNotIn(marker, message)
        self.assertLessEqual(len(_logged_event(logs.records[0])[1]["detail"]), 8192)

    async def test_process_lifecycle_shares_attempt_ownership_across_operations(
        self,
    ) -> None:
        events: list[str] = []
        services = []
        for name in ("first", "second"):
            service = Mock()
            service.identity = SimpleNamespace(implementation_ref=name)
            service.run = AsyncMock()
            services.append(service)
        configured = _process_plan(drain_timeout=330)
        credential = _signing_credential()
        lane_apis = tuple(_mock_hello_api(()) for _service in services)
        claims = _live_claims()
        status_board = ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        forced_shutdown = asyncio.Event()
        pace = AsyncMock(return_value=False)

        async def run_lanes(
            supplied_pace: object,
            *,
            operations: tuple[tuple[str, object], ...],
            stop_event: asyncio.Event,
        ) -> int:
            events.append("lanes")
            self.assertIs(supplied_pace, pace)
            self.assertIs(stop_event, status_board.stop_event)
            self.assertEqual(
                tuple(name for name, _ in operations),
                ("first", "second"),
            )
            first_lane = operations[0][1]
            second_lane = operations[1][1]
            for lane, api in zip((first_lane, second_lane), lane_apis, strict=True):
                self.assertIs(lane.keywords["claims"], claims)
                self.assertIs(lane.keywords["new_attempt_api"], sentinel.new_attempt_api)
                self.assertIs(lane.keywords["new_delivery_client"], sentinel.new_delivery_client)
                self.assertIs(lane.keywords["intake_api"], api)
                self.assertIs(lane.keywords["credential"], credential)
                self.assertIs(lane.keywords["forced_shutdown"], forced_shutdown)
                self.assertIs(lane.keywords["status_board"], status_board)
            self.assertEqual(len({id(api) for api in lane_apis}), 2)
            return 7

        with patch(
            "magnet_provider.provider_process.run_process_operations",
            side_effect=run_lanes,
        ):
            result = await _run_provider_lifecycle(
                pace,
                new_attempt_api=sentinel.new_attempt_api,
                new_delivery_client=sentinel.new_delivery_client,
                claims=claims,
                configured=configured,
                credential=credential,
                lane_resources=tuple(zip(services, lane_apis, strict=True)),
                status_board=status_board,
                forced_shutdown=forced_shutdown,
            )

        self.assertEqual(result, 7)
        self.assertEqual(events, ["lanes"])

    def test_hello_preparation_reloads_descriptions_in_configured_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = (root / "first.md", root / "second.md")
            for path, text in zip(paths, ("first old", "second old"), strict=True):
                path.write_text(text, encoding="utf-8")
            configured = _multi_implementation_plan(
                _product_with_hello_descriptions(paths)
            )
            first = _read_configured_hello_offerings(
                configured,
            )
            for path, text in zip(paths, ("first new", "second new"), strict=True):
                path.write_text(text, encoding="utf-8")
            second = _read_configured_hello_offerings(
                configured,
            )

        self.assertEqual(
            [_hello_descriptions(first), _hello_descriptions(second)],
            [["first old", "second old"], ["first new", "second new"]],
        )

    async def test_hello_unavailability_repeats_at_configured_cadence(self) -> None:
        accepted_at = datetime(2026, 7, 29, tzinfo=UTC)
        client = _mock_hello_api(())
        pace = AsyncMock(side_effect=(False, True))
        stop = asyncio.Event()
        with tempfile.TemporaryDirectory() as temporary:
            paths = (
                Path(temporary) / "first.md",
                Path(temporary) / "second.md",
            )
            for path, text in zip(paths, ("first old", "second old"), strict=True):
                path.write_text(text, encoding="utf-8")
            configured = _multi_implementation_plan(
                _product_with_hello_descriptions(paths)
            )

            async def publish(**_snapshot: object) -> object:
                if client.publish_hello.await_count == 1:
                    for path, text in zip(
                        paths,
                        ("first latest", "second latest"),
                        strict=True,
                    ):
                        path.write_text(text, encoding="utf-8")
                    raise _hello_failure(503)
                return HelloAccepted(_SIGNING_IDENTITY.provider_ref, accepted_at)

            client.publish_hello = AsyncMock(side_effect=publish)
            with self.assertLogs("magnet_provider", logging.INFO) as logs:
                result = await _publish_provider_hello(
                    pace,
                    configured=configured,
                    provider_ref=_signing_credential().provider_ref,
                    hello_api=client,
                    stop_event=stop,
                    status_board=Mock(),
                )

        self.assertEqual(result, 0)
        self.assertEqual(
            [
                _hello_descriptions(call.kwargs["analysis_offerings"])
                for call in client.publish_hello.await_args_list
            ],
            [
                ["first old", "second old"],
                ["first latest", "second latest"],
            ],
        )
        self.assertEqual(pace.await_args_list, [call(stop, 60.0), call(stop, 60.0)])
        rendered = [_logged_event(record) for record in logs.records]
        self.assertIn("503", rendered[0][1]["detail"])
        self.assertLessEqual(len(rendered[0][1].pop("detail")), 8192)
        self.assertEqual(
            rendered,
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


    async def test_preflight_prepares_every_implementation_in_order(self) -> None:
        product = _multi_implementation_product()
        lanes = tuple(
            ConfiguredAnalysisLane(item, _lane_policy())
            for item in product.implementations
        )
        plan = ConfiguredProvider(
            "multi_fixture",
            "fixture.config.v1",
            _SIGNING_IDENTITY,
            _shared_policy(drain_timeout=330),
            lanes,
        )
        credential = _signing_credential()
        prepare = Mock()

        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(plan, credential, b"credential"),
        ), patch(
            "magnet_provider.provider_process._load_server_https_settings", return_value=(sentinel.https, None),
        ), patch(
            "magnet_provider.provider_process._prepare_api_settings"
        ), patch(
            "magnet_provider.provider_process._read_configured_hello_offerings", return_value=(),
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

    async def test_partial_signal_registration_is_unwound(self) -> None:
        primary = RuntimeError("private signal registration failure")
        events: list[str] = []
        loop = asyncio.get_running_loop()

        def remove_handler(_handled_signal: signal.Signals) -> bool:
            events.append("signal_remove")
            return True

        with patch(
            "magnet_provider.provider_process._load_startup_inputs",
            return_value=(_process_plan(drain_timeout=330), _signing_credential(), b"credential"),
        ), patch.object(AnalysisLaneService, "prepare"), patch.object(
            loop, "add_signal_handler", side_effect=(None, primary),
        ), patch.object(
            loop, "remove_signal_handler", side_effect=remove_handler,
        ) as remove_signal, patch(
            "magnet_provider.provider_process.ProviderAPI",
        ) as construct:
            with self.assertRaises(RuntimeError) as raised:
                await _run_provider(
                    _product(), Path("/unused"), maximum_shutdown_drain_seconds=330,
                )

        self.assertIs(raised.exception, primary)
        remove_signal.assert_called_once_with(signal.SIGINT)
        construct.assert_not_called()
        self.assertEqual(events, ["signal_remove"])


class ProviderLaneServiceCompositionTests(_ProviderProcessTestCase):
    async def test_activation_failure_closes_published_owner_before_serving(
        self,
    ) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        admit = AsyncMock()
        spec = _configured_lane_with_runtime_events(
            runtime,
            events,
            processor=_TrackingProcessor("other_analysis", ready=True),
        )

        with self.assertRaises(InvalidAnalysisRuntimeStartupError) as raised:
            await _run_with_implementation(spec, admit, events)

        self.assertIs(raised.exception.identity, spec.implementation.identity)
        self.assertEqual(raised.exception.detail, "invalid_running_lane")
        runtime.aclose.assert_awaited_once_with()
        admit.assert_not_awaited()
        self.assertLess(events.index("construct"), events.index("activate"))

    async def test_activation_failure_closes_constructed_owner(self) -> None:
        events: list[str] = []
        runtime = _ready_runtime()
        private = ValueError("/private/path?api_key=secret\nforged")
        prepare = Mock(side_effect=private)
        spec = _configured_lane_with_activation(runtime, prepare)
        admit = AsyncMock()

        with self.assertLogs(
            "magnet_provider",
            level="ERROR",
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
        self.assertNotIn("/private/path", logs.records[0].getMessage())
        self.assertNotIn("api_key", logs.records[0].getMessage())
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
        lane = admit.call_args.kwargs["lane"]
        self.assertIs(lane.configured.policy, spec.policy)
        self.assertIs(lane.runtime_owner, runtime)
        self.assertIs(lane.identity, spec.implementation.identity)
        self.assertEqual(
            [event for event in events if event in _RUNTIME_ORDER_EVENTS],
            list(_RUNTIME_ORDER_EVENTS),
        )
        runtime.aclose.assert_awaited_once_with()


class _FeedRecoveryResponseStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body



def _hello_failure(status, code=None):
    failure = ApiFailure("confirm provider Hello acceptance", "fixture refusal",
        response=HttpResponse(status, (), b""))
    failure.problem_code = code
    return failure


def _mock_hello_api(outcomes):
    return Mock(
        publish_hello=AsyncMock(side_effect=outcomes), retire=AsyncMock(),
        can_refresh_hello=lambda failure: failure.status == 503,
    )


def _live_claims():
    return AttemptClaims.live(limits=LiveAttemptLimits(
        maximum_attempts=4,
        maximum_control_bytes=4 * 131072,
        maximum_pending_terminal_bytes=4 * 2097152,
    ))


def _process_api_factory(events, *, hello=None):
    roles = iter(("hello", "intake"))

    def construct(*_arguments, **_keywords):
        role = next(roles)
        api = hello if role == "hello" and hello is not None else _mock_hello_api((HelloAccepted(
            _SIGNING_IDENTITY.provider_ref, datetime(2026, 7, 29, tzinfo=UTC),
        ),))
        original_retire = api.retire

        async def retire(*, owner):
            if owner is not api:
                raise AssertionError("Process changed its API owner")
            events.append(f"{role}_retire")
            return await original_retire(owner=owner)

        api.retire = AsyncMock(side_effect=retire)
        return api

    return construct


class _HelloTransport:
    """Script responses at the SDK transport port; performs no socket I/O."""

    retirement_confirmed = True
    pending_owner = None
    last_failure = None

    def __init__(self, handler):
        self.handler = handler

    async def exchange(self, request, **_limits):
        response = await self.handler(request)
        try:
            return HttpResponse(response.status_code, tuple(response.headers.raw), await response.aread())
        finally:
            await response.aclose()

    async def retire(self, **_owner):
        pass


def _feed_recovery_response(status, document, headers=None):
    return httpx.Response(status, headers={"content-type": "application/json", "nmr-api-topology": "dev-local", "cache-control": "no-store", "x-request-id": "request:test", **(headers or {})},
        stream=_FeedRecoveryResponseStream(canonical_json_bytes(document)))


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


class _ExecutionForbiddenProcessor:
    def create_session(
        self, *, authority, report_availability, wait_before_retry,
    ):
        raise AssertionError("processor session creation was not expected")


class _ReadyProcessor(_ExecutionForbiddenProcessor):
    analysis_kind_ref = _ADMISSION_IDENTITY.analysis_kind_ref

    def __init__(self, readiness: tuple[bool, ...] = (True,)) -> None:
        self._readiness = iter(readiness)
        self.readiness_checks = 0

    async def ensure_ready(self) -> bool:
        self.readiness_checks += 1
        return next(self._readiness)


class _FixtureReadyProcessor(_ReadyProcessor):
    analysis_kind_ref = "fixture_analysis"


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


def _logged_event(record: logging.LogRecord) -> tuple[str, dict[str, object]]:
    return (
        record.levelname,
        _event_message_facts(record.getMessage()),
    )


def _event_message_facts(message: str) -> dict[str, object]:
    # A semicolon inside a quoted diagnostic is text, not a fact separator.
    separators = [
        token.start[1]
        for token in tokenize.generate_tokens(io.StringIO(message).readline)
        if token.type == tokenize.OP and token.string == ";"
    ]
    starts = [0] + [position + 1 for position in separators]
    ends = separators + [len(message)]
    return {
        name: ast.literal_eval(value)
        for start, end in zip(starts, ends)
        for field in (message[start:end].strip(),)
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
        ),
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


def _hello_descriptions(offerings: tuple[AnalysisOffering, ...]) -> list[str]:
    return [offering.description for offering in offerings]


def _multi_implementation_plan(
    product: ProviderProduct,
) -> ConfiguredProvider:
    return ConfiguredProvider(
        product.product_id,
        "fixture.config.v1",
        _SIGNING_IDENTITY,
        _shared_policy(drain_timeout=330),
        tuple(
            ConfiguredAnalysisLane(implementation, _lane_policy())
            for implementation in product.implementations
        ),
    )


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
        tempfile.TemporaryDirectory() as outbox_parent,
        _startup_patches(events, spec),
        _implementation_process_patches(admit, events, implementation),
        patch.object(loop, "add_signal_handler"),
        patch.object(loop, "remove_signal_handler"),
    ):
        return await _run_provider(
            _product(implementation),
            Path("/unused"),
            maximum_shutdown_drain_seconds=330,
        )


def _startup_patches(
    events: list[str],
    spec: ConfiguredAnalysisLane,
) -> ExitStack:
    return _process_patches_with_status(
        _load_startup_inputs=Mock(
            return_value=(
                _process_plan(drain_timeout=330, spec=spec),
                _signing_credential(),
                b"credential",
            )
        ),
        ProviderAPI=Mock(side_effect=_process_api_factory(events)),
        _read_configured_hello_offerings=Mock(
            return_value=()
        ),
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
    }
    service = {
        name: value
        for name, value in replacements.items()
        if name in service_names
    }
    process = {
        name: value
        for name, value in replacements.items()
        if name not in service_names
        and name != "lane_run"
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


def _process_plan(
    *,
    drain_timeout: float,
    spec: ConfiguredAnalysisLane | None = None,
) -> ConfiguredProvider:
    if spec is None:
        spec = _lane_spec(E01_IMPLEMENTATION, _lane_policy(), Mock())
    return ConfiguredProvider(
        product_id="fixture",
        config_schema_id="fixture.config.v1",
        signing_identity=_SIGNING_IDENTITY,
        shared=_shared_policy(drain_timeout=drain_timeout),
        lanes=(spec,),
    )


def _shared_policy(*, drain_timeout: float) -> ProviderSharedPolicy:
    return ProviderSharedPolicy(
        server_a_origin="https://api.example.test",
        server_a_proxy_socket="/run/provider-api/proxy.sock",
        server_a_http_io_timeout_seconds=30,
        server_a_retirement_seconds=3,
        server_a_topology="dev-local",
        server_a_tls_ca_certificate_path=None,
        shutdown_drain_timeout_seconds=drain_timeout,
        hello_display_name="Fixture provider",
        hello_description="Fixture service",
        hello_publication_interval_seconds=60,
        delivery=ProviderDeliveryPolicy(DeliveryEndpoint("https://api.example.test", "provider:nmr-core", Path("/run/provider-delivery/api.sock"), 65531), 30, 5),
    )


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
        profile=_SIGNING_IDENTITY.profile,
        provider_ref=_SIGNING_IDENTITY.provider_ref,
        credential_ref=_SIGNING_IDENTITY.credential_ref,
        private_key=Ed25519PrivateKey.generate(),
    )


def _credential(
    private_key: Ed25519PrivateKey,
    *,
    public_key: Ed25519PrivateKey | None = None,
    provider_ref: str = "provider:nmr-core",
    credential_ref: str = "credential:run-nmr-core-ed25519",
) -> bytes:
    public_source = private_key if public_key is None else public_key
    document = {
        "algorithm": "ed25519",
        "credential_ref": credential_ref,
        "principal_ref": provider_ref,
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
        "schema_id": "nmr.provider.private_signing_credential.v1",
    }
    return canonical_json_bytes(document) + b"\n"


_CONFIG = """\
schema_id = "magnet.provider.process.config.v1-7"
product_id = "default"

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

[implementations.e02]
operational_poll_interval_seconds = 5

[implementations.e02.run_generation]
id = "test-generation"
not_before = 2026-07-17T00:00:00Z

[implementations.e02.feed]
page_size = 50
maximum_pages = 2

[implementations.e02.attempt_observation]
maximum_gap_seconds = 90

[implementations.e02.analysis_unavailable]
initial_retry_interval_seconds = 5
maximum_retry_interval_seconds = 60
"""


def _binding_config_bytes(path: Path, **_kwargs: object) -> bytes:
    examples = {
        "e01.toml": Path(
            "/reviewed-root/models/e_01_jvae_nmrexp/provider/e01.toml.example"
        ),
        "e02.toml": Path(
            "/reviewed-root/models/e_02_ch_nmrexp/provider/e02.toml.example"
        ),
    }
    return examples[path.name].read_bytes()


_REAL_ASYNCIO_SLEEP = asyncio.sleep


async def _yield_cleanup_retry(_seconds):
    await _REAL_ASYNCIO_SLEEP(0)
