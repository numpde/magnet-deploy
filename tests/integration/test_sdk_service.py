"""One ordinary G01 Job through the migrated SDK composition.

The test starts the normal provider_core.runner command as a local subprocess;
its worker imports this module through PYTHONPATH. The only fixture patch is
G01's scientific namespace. HTTPS, chat, JobService, AnalysisSession,
AnalysisCalls, runner protocol and durable delivery are real.
"""

from provider_core.diagnostic_reporting import ReportingSettings
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import ssl
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from provider_core.api import ProviderAPI
from provider_core.api_config import api_settings_with_material
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.delivery_store import DeliveryQueue, QueueLimits
from provider_core.diagnostics import failure_evidence
from provider_core.execution_setup import ExecutionSettings
from provider_core.scientific import AssetAccess, Contribution, operation
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.transport import HttpTransport
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from provider_core.interpreter_settings import InterpreterSettings, read_interpreter_endpoints
from magnet_provider.provider_process import OfferingSettings, service_factory
from magnet_provider.runner_lifecycle import RETIREMENT_SECONDS
from magnet_provider_bindings.g_01_nmr_forward import application as g01
from magnet_provider_bindings.g_01_nmr_forward.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.g_01_nmr_forward.scientific import Prediction
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput

PROVIDER_REF = "provider:magnet-sdk-e2e"
JOB_REF = "job:magnet-sdk-e2e"
ATTEMPT_REF = "execution_attempt:sha256:" + "b" * 64

INPUT = (
    b"SMILES: CCO\n"
    b"Solvent: CDCl3\n"
)


class FixtureContribution(Contribution):
    """Deterministic typed science, substituted at G01's binding boundary."""

    def initialize(self, *, assets: AssetAccess) -> None:
        self.ready = True

    @operation()
    def predict(self, *, value: ForwardInput) -> Prediction:
        if (not self.ready) or (value != ForwardInput(smiles="CCO", h_solvent="CDCl3", c_solvent="CDCl3")):
            raise ValueError("Unexpected G01 fixture input")

        return Prediction(
            projected_atom_mapped_cxsmiles="[CH3:1][CH2:2][OH:3]",
            h_atom_indices=(0, 1, 2),
            h_shifts_ppm=(1.2, 3.6, 4.8),
            h_reported_j_candidates_hz=((7.1,), (7.1,), ()),
            h_reported_j_count_probabilities=((0.9, 0.1), (0.9, 0.1), (1.0,)),
            h_multiplicity=("t", "q", "s"),
            c_atom_indices=(0, 1, 2),
            c_shifts_ppm=(18.2, 58.4, 63.1),
        )

    def close(self) -> None:
        self.ready = False


def construct_fixture(*, startup: dict) -> FixtureContribution:
    return FixtureContribution()


class ScriptedServer:
    def __init__(self):
        self.origin = ""
        self.hello_count = 0
        self.start_count = 0
        self.chat_count = 0
        self.paths = []

    def handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.dispatch()

            def do_POST(self):
                self.dispatch()

            def do_PUT(self):
                self.dispatch()

            def log_message(self, *_):
                pass

            def dispatch(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))

                owner.paths.append((self.command, self.path))

                if self.path.startswith("/provider/"):
                    assert self.headers.get("Signature"), "provider route was not signed"

                document = owner.reply(self.command, self.path, body, self.headers)
                encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Nmr-Api-Topology", "dev-local")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return Handler

    def reply(self, method, target, body, headers):
        if (method == "POST") and (target == "/chat/completions"):
            assert headers.get("Authorization") == "Bearer model-key"
            request = json.loads(body)

            assert any(
                ((m.get("role") == "user") and ("SMILES: CCO" in m.get("content", "")))
                for m in request["messages"]
            )

            self.chat_count += 1

            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "submit_interpretation",
                                        "arguments": json.dumps(
                                            {"value": {"smiles": "CCO", "solvent": "CDCl3"}, "verbosity": "medium"}
                                        ),
                                    },
                                }
                            ],
                        },
                    }
                ]
            }

        if (method == "POST") and (target == "/provider/v1/hello"):
            hello = json.loads(body)

            assert hello["schema_id"] == "nmr.provider.hello_request.v1"
            assert all((o["analysis_kind_ref"] == ANALYSIS_KIND_REF) for o in hello["analysis_offerings"])
            self.hello_count += 1

            return {
                "schema_id": "nmr.provider.hello_response.v1",
                "provider_ref": PROVIDER_REF,
                "accepted_at": "2026-11-30T00:00:00Z",
            }

        if (method == "GET") and (urlsplit(target).path == "/provider/v1/jobs"):
            query = parse_qs(urlsplit(target).query)

            assert query["analysis_kind_ref"] == [ANALYSIS_KIND_REF]
            assert query["has_provider_execution_attempt"] == ["false"]

            return {
                "schema_id": "nmr.provider.jobs.list.response.v1",
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "has_provider_execution_attempt": False,
                "next_cursor": None,
                "jobs": [
                    {
                        "job_ref": JOB_REF,
                        "analysis_kind_ref": ANALYSIS_KIND_REF,
                        "input_schema_id": "nmr.job.specification.text.v1",
                        "input_fingerprint": "sha256:" + sha256(INPUT).hexdigest(),
                        "input_byte_length": len(INPUT),
                        "created_at": "2026-11-30T00:00:00Z",
                    }
                ],
            }

        if (method == "POST") and (target == "/provider/v1/execution-attempts/start"):
            start = json.loads(body)

            assert start["job_ref"] == JOB_REF
            self.start_count += 1

            return {
                "schema_id": "nmr.provider.execution_attempt_start_response.v1",
                "execution_attempt_ref": ATTEMPT_REF,
                "job_ref": JOB_REF,
                "provider_ref": PROVIDER_REF,
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "state": "in_progress",
                "replayed": False,
                "started_at": "2026-11-30T00:00:00Z",
            }

        if (method == "GET") and (target == f"/provider/v1/jobs/{JOB_REF}/input?analysis_kind_ref={ANALYSIS_KIND_REF}"):
            return {
                "schema_id": "nmr.provider.job_input.read.response.v1",
                "job_ref": JOB_REF,
                "canonical_input_base64": b64encode(INPUT).decode(),
                "input_schema_id": "nmr.job.specification.text.v1",
                "input_byte_length": len(INPUT),
                "input_fingerprint": "sha256:" + sha256(INPUT).hexdigest(),
            }

        if (method == "GET") and (target == f"/provider/v1/execution-attempts/{ATTEMPT_REF}"):
            return {
                "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                "execution_attempt_ref": ATTEMPT_REF,
                "job_ref": JOB_REF,
                "job_state": "open",
                "state": "in_progress",
            }

        if (method == "PUT") and (target == f"/provider/v1/execution-attempts/{ATTEMPT_REF}/progress"):
            progress = json.loads(body)

            return {
                "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
                "execution_attempt_ref": ATTEMPT_REF,
                "phase": progress["phase"],
                "condition_code": progress["condition_code"],
                "updated_at": "2026-11-30T00:00:01Z",
            }

        raise AssertionError(f"Unexpected HTTPS request: {method} {target}")


class MagnetSDKServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_job_is_admitted_executed_and_durably_handed_off(self):
        # This constructor's module path is imported by the native runner child.
        # The test module therefore must be present in the runner's read-only
        # test mount/PYTHONPATH.
        with (
            patch.object(g01.scientific, "Inference", FixtureContribution),
            patch.object(g01.scientific, "construct", construct_fixture),
        ):
            async with asyncio.timeout(45):
                await self.run_service_fixture()

    async def run_service_fixture(self):
        wire = ScriptedServer()

        with TemporaryDirectory(prefix="magnet-sdk-service-") as temporary:
            root = Path(temporary)

            write_test_certificates(root)
            server = ThreadingHTTPServer(("127.0.0.1", 0), wire.handler())
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)

            context.load_cert_chain(root / "server.pem", root / "server-key.pem")
            server.socket = context.wrap_socket(server.socket, server_side=True)
            wire.origin = f"https://localhost:{server.server_port}"
            thread = Thread(target=server.serve_forever, daemon=True)

            thread.start()

            interpreter_dir = root / "interpreter"

            interpreter_dir.mkdir(mode=0o700)

            (interpreter_dir / "endpoint.toml").write_text(
                f'model = "scripted-model"\n'
                f'url = "{wire.origin}/chat/completions"\n'
                f'key_file = "model.key"\n'
                f'ca_file = "ca.pem"\n'
                f'reasoning_effort = "none"\n',
                encoding="utf-8",
            )

            (interpreter_dir / "model.key").write_text("model-key\n", encoding="ascii")
            (interpreter_dir / "model.key").chmod(0o600)
            (interpreter_dir / "ca.pem").write_bytes((root / "ca.pem").read_bytes())
            (interpreter_dir / "ca.pem").chmod(0o600)

            runner_process = None
            runner_log = None
            queue = None
            inbox = None

            try:
                signing_key = ed25519.Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
                identity = SigningIdentity(wire.origin, "credential:magnet-test", signing_key)
                credential = signing_credential(signing_key)
                ca_bytes = (root / "ca.pem").read_bytes()

                api_fields = {
                    "origin": wire.origin,
                    "profile": "dev-local",
                    "topology": "dev-local",
                    "provider_ref": PROVIDER_REF,
                    "credential_file": "/credential",
                    "ca_file": "/ca",
                    "exchange_seconds": 5,
                    "retirement_seconds": 2,
                }

                (_, _, publication) = api_settings_with_material(
                    api_fields,
                    lambda path, **_options: {"/credential": credential, "/ca": ca_bytes}[path]
                )

                def transport():
                    return HttpTransport(
                        trust=ssl.create_default_context(cafile=str(root / "ca.pem")),
                        exchange_seconds=5,
                        retirement_seconds=2,
                    )

                api_instances = []

                def new_api():
                    api = ProviderAPI(identity, transport(), expected_topology="dev-local")

                    api_instances.append(api)

                    return api

                endpoint = DeliveryEndpoint(wire.origin, PROVIDER_REF, root / "delivery.sock")
                runner_directory = root / "runner"

                runner_directory.mkdir(mode=0o700)
                lease_file = runner_directory / ".owner-session.lock"

                lease_file.touch(mode=0o600)
                lease_file.chmod(0o600)
                scratch_directory = root / "runner-scratch"
                status_directory = root / "runner-status"

                scratch_directory.mkdir(mode=0o700)
                status_directory.mkdir(mode=0o700)
                runner_log = (root / "runner.log").open("wb")
                runner_environment = dict(os.environ)
                test_module_directory = str(Path(__file__).resolve().parent)

                runner_environment["PYTHONPATH"] = os.pathsep.join(
                    filter(None, (test_module_directory, runner_environment.get("PYTHONPATH", "")))
                )

                runner_process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "provider_core.runner",
                        "--role",
                        g01.RUNNER_REF,
                        "--socket",
                        str(runner_directory / "runner.sock"),
                        "--scratch",
                        str(scratch_directory),
                        "--status-directory",
                        str(status_directory),
                        "--owner-session-lifetime",
                        "--startup-seconds",
                        "20",
                        "--terminate-seconds",
                        "5",
                        "--kill-seconds",
                        "2",
                        "--cleanup-seconds",
                        "5",
                        "--",
                        sys.executable,
                        "-m",
                        "provider_core.process_worker",
                    ],
                    env=runner_environment,
                    stdin=subprocess.DEVNULL,
                    stdout=runner_log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )

                queue_path = root / "queue"

                queue_path.mkdir(mode=0o700)
                queue = DeliveryQueue(queue_path, limits=QueueLimits(2, 1048576, 2, 1048576))
                stopping = asyncio.Event()
                execution_stopping = asyncio.Event()

                inbox = SharedDeliveryInbox(
                    queue,
                    SharedDeliverySocket(endpoint.socket_path, None),
                    request_seconds=3,
                    on_accepted=lambda _outcome: stopping.set(),
                    on_failure=lambda _failure, facts: self.fail(f"delivery inbox failure: {facts}"),
                )

                await inbox.start()

                endpoints = read_interpreter_endpoints(interpreter_dir)

                interpreter = InterpreterSettings.from_config(
                    {
                        "endpoints": endpoints,
                        "transport": {"retirement_seconds": 2, "request_bytes": 1048576, "response_bytes": 262144},
                        "policy": {
                            "interpretation_budget_seconds": 30,
                            "end_model_visit_after_turns": 4,
                            "end_model_visit_after_rejections": 2,
                            "total_http_attempts_per_turn": 1,
                            "connection_timeout_seconds": 3,
                            "retain_history_up_to_bytes": 262144,
                            "retain_history_up_to_records": 12,
                            "reject_combined_messages_and_tools_over_bytes": 524288,
                        },
                    }
                )

                execution = ExecutionSettings(
                    {
                        "backend": "process",
                        "host": {
                            "input_bytes": 1048576,
                            "result_bytes": 1048576,
                            "state_values": 1,
                            "progress_records": 1,
                            "initialization_seconds": 30,
                            "retirement_seconds": 5,
                        },
                        "operation_policy": {
                            "queue_stop_request_seconds": 2,
                            "execution_stop_request_seconds": 30,
                            "cleanup_overdue_flag_seconds": 5,
                            "reject_encoded_input_over_bytes": 1048576,
                            "reject_encoded_result_over_bytes": 1048576,
                        },
                        "resource_requirement": [],
                    }
                )

                runner = {
                    "role": g01.RUNNER_REF,
                    "socket": str(runner_directory / "runner.sock"),
                    "lease_file": str(lease_file),
                    "startup_seconds": 30,
                    "retirement_seconds": RETIREMENT_SECONDS,
                }

                announcement = AnalysisOffering(ANALYSIS_KIND_REF, g01.DESCRIPTION.read_text(encoding="utf-8").strip())
                settings = OfferingSettings(g01, runner, execution, endpoints, interpreter, announcement)

                deployment = {
                    "hello": {"display_name": "Magnet SDK test", "description": "G01 service integration"},
                    "service": {
                        "limits": {
                            "maximum_control_bytes": 1048576,
                            "maximum_pending_terminal_bytes": 131072,
                            "maximum_input_bytes": 1048576,
                        },
                        "policy": {
                            "feed_seconds": 0.02,
                            "hello_seconds": 60,
                            "observation_seconds": 0.05,
                            "drain_retry_seconds": 0.02,
                            "settle_seconds": 5,
                        },
                        "delivery_retry": {"initial_seconds": 0.02, "max_seconds": 0.1},
                        "observation_recovery": {"gap_seconds": 2, "backoff_max_seconds": 0.1},
                        "condition_recovery": {"window_seconds": 2, "backoff_max_seconds": 0.1},
                    },
                }

                clients = SimpleNamespace(
                    provider_ref=PROVIDER_REF,
                    new_api=new_api,
                    new_delivery=lambda: SharedDeliveryClient(
                        endpoint,
                        publication,
                        exchange_seconds=3,
                        retirement_seconds=2
                    ),
                )

                factory = service_factory(deployment, clients, ("model-key",), reporting=ReportingSettings())
                failure = RuntimeError("fixture retired Hello timeout")
                retry_api = SimpleNamespace(can_refresh_hello=Mock(return_value=True))
                retry = factory.keywords["new_hello_retry_policy"](retry_api)

                self.assertEqual(0.1, retry(failure))
                retry_api.can_refresh_hello.assert_called_once_with(failure)
                retry_api.can_refresh_hello.return_value = False

                with self.assertRaises(RuntimeError) as caught:
                    retry(failure)

                self.assertIs(failure, caught.exception)

                service = None

                async with open_one(settings) as offering:
                    service = factory(offerings=(offering,), stopping=stopping, execution_stopping=execution_stopping)

                    try:
                        await service.serve()
                    except BaseException as error:
                        print(json.dumps(failure_evidence(error, secrets=("model-key",))), flush=True)
                        raise

                    self.assertTrue(service.shutdown_ready)
                    self.assertFalse(service.claims.live_owners())

                self.assertGreaterEqual(wire.hello_count, 1)
                self.assertEqual((wire.start_count, wire.chat_count), (1, 1))
                self.assertTrue(any((path == "/provider/v1/execution-attempts/start") for (_, path) in wire.paths))

                self.assertFalse(
                    any(
                        path.endswith("/complete")
                        for (_, path) in wire.paths
                    ),
                    "terminal API publication belongs to the durable delivery owner",
                )

                retained = queue.next_pending(wire.origin, PROVIDER_REF)

                self.assertIsNotNone(retained)
                terminal = json.loads(retained.body)
                report = json.loads(b64decode(terminal["canonical_result_base64"]))

                self.assertEqual(terminal["result_schema_id"], g01.RESULT_FORMAT)
                self.assertEqual(report["schema_id"], g01.RESULT_FORMAT)
                self.assertEqual(report["model_input"], {"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "CDCl3"})
                self.assertEqual(report["prediction"]["h_atom_indices"], [0, 1, 2])
                handoff = queue.next_pending_handoff(wire.origin, PROVIDER_REF)

                self.assertEqual(handoff.publication.credential_bytes, credential)
                self.assertEqual(handoff.publication.ca_bytes, ca_bytes)
                self.assertFalse(any(api.last_failure for api in api_instances))
                await inbox.close()
                inbox = None

                queue.close()
                queue = DeliveryQueue(queue_path, limits=QueueLimits(2, 1048576, 2, 1048576))

                self.assertEqual(queue.next_pending(wire.origin, PROVIDER_REF).body, retained.body)
            finally:
                cleanup = []

                if inbox is not None:
                    try:
                        await inbox.close()
                    except BaseException as error:
                        cleanup.append(error)

                if queue is not None:
                    try:
                        queue.close()
                    except BaseException as error:
                        cleanup.append(error)

                if runner_process is not None:
                    if runner_process.poll() is None:
                        runner_process.send_signal(signal.SIGTERM)

                    try:
                        code = await asyncio.to_thread(runner_process.wait, 10)
                    except subprocess.TimeoutExpired:
                        runner_process.kill()
                        code = await asyncio.to_thread(runner_process.wait, 5)

                        cleanup.append(TimeoutError("SDK runner supervisor did not stop within its fixture deadline"))

                    if code != 0:
                        cleanup.append(
                            RuntimeError(f"SDK runner supervisor exited with {code}; log={root / 'runner.log'}")
                        )

                if runner_log is not None:
                    runner_log.close()

                    if cleanup:
                        print((root / "runner.log").read_text(), flush=True)

                for operation_ in (server.shutdown, server.server_close, thread.join):
                    try:
                        operation_()
                    except BaseException as error:
                        cleanup.append(error)

                if cleanup:
                    raise BaseExceptionGroup("Service fixture cleanup failed", cleanup)


@asynccontextmanager
async def open_one(settings):
    async with AsyncExitStack() as stack:
        yield await settings.open(stack, generation="magnet-sdk-service-e2e", reporting=ReportingSettings())


def write_test_certificates(root):
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Magnet test CA")])

    ca = (
        x509
        .CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )

    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    server_cert = (
        x509
        .CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")]))
        .issuer_name(ca.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(ca_key, hashes.SHA256())
    )

    (root / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    (root / "server.pem").write_bytes(server_cert.public_bytes(serialization.Encoding.PEM))

    (root / "server-key.pem").write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()
        )
    )


def signing_credential(key):
    public_der = (
        key
        .public_key()
        .public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )

    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()
    )

    return (
        json
        .dumps(
            {
                "schema_id": "nmr.provider.private_signing_credential.v1",
                "profile": "dev-local",
                "principal_ref": PROVIDER_REF,
                "credential_ref": "credential:magnet-test",
                "algorithm": "ed25519",
                "public_key_spki_der_b64": b64encode(public_der).decode(),
                "private_key_pkcs8_pem": private_pem.decode(),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        .encode()
        + b"\n"
    )


class OfferingCooldownCompositionTest(unittest.IsolatedAsyncioTestCase):
    async def test_offering_delay_uses_its_live_minimum_and_does_not_crossgate(self):
        """Bind each actual JobOffering to only its own configured interpreter services."""

        class FakeSession:
            def close(self):
                pass

        class FakeHost:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False

        class FakeExecution:
            operation_policy = object()

            def create_host(self, *, process_session, load_reporting):
                self.startup_reporting = load_reporting()

                return FakeHost()

            async def start_contribution(self, **_):
                return object()

        first_services = [SimpleNamespace(retry_seconds=12), SimpleNamespace(retry_seconds=0)]
        second_services = [SimpleNamespace(retry_seconds=4), SimpleNamespace(retry_seconds=8)]

        def settings(services):
            interpreter = SimpleNamespace(
                services=services,
                diagnostic_secrets=(),
                new_interpreter=lambda *, reporting: object()
            )

            return OfferingSettings(
                g01,
                {},
                FakeExecution(),
                (),
                interpreter,
                AnalysisOffering(ANALYSIS_KIND_REF, "G01 cooldown fixture"),
            )

        first_settings = settings(first_services)
        second_settings = settings(second_services)
        startup_reporting = ReportingSettings()

        with patch(
            "magnet_provider.provider_process.RunnerSession.from_config",
            side_effect=lambda _config: FakeSession(),
        ):
            async with AsyncExitStack() as stack:
                first = await first_settings.open(stack, generation="first", reporting=startup_reporting)
                second = await second_settings.open(stack, generation="second", reporting=startup_reporting)

                self.assertIs(startup_reporting, first_settings.execution.startup_reporting)
                self.assertIs(startup_reporting, second_settings.execution.startup_reporting)

                first_reporting = ReportingSettings(logging_level_name="INFO")
                second_reporting = ReportingSettings(logging_level_name="WARNING")

                with patch(
                    "magnet_provider.provider_process.reporting_settings",
                    side_effect=[first_reporting, second_reporting],
                ) as snapshots:
                    first_attempt = first.new_session()
                    next_attempt = first.new_session()

                self.assertEqual(2, snapshots.call_count)
                self.assertIs(first_reporting, first_attempt.reporting)
                self.assertIs(second_reporting, next_attempt.reporting)

                self.assertEqual(0, first.pre_start_delay_seconds())
                self.assertEqual(4, second.pre_start_delay_seconds())

                first_services[1].retry_seconds = 7

                self.assertEqual(7, first.pre_start_delay_seconds())
                self.assertEqual(4, second.pre_start_delay_seconds())

                second_services[0].retry_seconds = 0

                self.assertEqual(0, second.pre_start_delay_seconds())
                self.assertEqual(7, first.pre_start_delay_seconds())
