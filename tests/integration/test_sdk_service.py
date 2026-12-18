"""G01 success and refusal handoffs through the migrated SDK composition.

The test starts the normal provider_core.runner command as a local subprocess;
its worker imports this module through PYTHONPATH. The only fixture patch is
G01's scientific namespace. HTTPS, chat, JobService, AnalysisSession,
AnalysisCalls, runner protocol and durable delivery are real.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from http.client import HTTPMessage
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

from provider_core.analysis_calls import AnalysisCalls
from provider_core.api import ProviderAPI
from provider_core.api_config import api_settings_with_material
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.delivery_client import DeliveryEndpoint
from provider_core.delivery_store import DeliveryOutcome, DeliveryQueue, QueueLimits
from provider_core.diagnostic_reporting import ReportingSettings
from provider_core.diagnostics import failure_evidence
from provider_core.execution_setup import ExecutionSettings
from provider_core.scientific import AssetAccess, Contribution, operation
from provider_core.shared_delivery_client import SharedDeliveryClient
from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
from provider_core.transport import HttpTransport
from provider_core.validation.upstream.nmr.v1.hello import AnalysisOffering

from provider_core.interpreter_settings import InterpreterSettings, read_interpreter_endpoints
from provider_core.job_service import JobOffering
from magnet_provider.provider_process import OfferingSettings, service_factory
from magnet_provider.provider_process import main as provider_main
from magnet_provider.provider_product import ProviderProduct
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

REFUSAL_JOB_REF = "job:magnet-sdk-e2e-refusal"
REFUSAL_ATTEMPT_REF = "execution_attempt:sha256:" + "c" * 64
REFUSAL_INPUT = b"The first input does not supply the proton multiplicities.\n"
MODEL_REASON = "The signal at 7.26 ppm has no assigned multiplicity."
MODEL_REPORT = MODEL_REASON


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
    def __init__(
        self,
        *,
        two_jobs: bool = False,
        model_report: str = MODEL_REPORT,
        read_report_history: bool = False,
    ) -> None:
        self.origin = ""
        self.hello_count = 0
        self.start_count = 0
        self.chat_count = 0
        self.paths = []
        self.two_jobs = two_jobs
        self.model_report = model_report
        self.read_report_history = read_report_history
        self.history_endpoint_visits = 0
        self.history_reads = 0
        self.history_exposures = 0
        self.job_inputs = {JOB_REF: INPUT}
        self.attempt_refs = {JOB_REF: ATTEMPT_REF}

        if two_jobs:
            self.job_inputs = {REFUSAL_JOB_REF: REFUSAL_INPUT, **self.job_inputs}

            self.attempt_refs[REFUSAL_JOB_REF] = REFUSAL_ATTEMPT_REF

        self.started_jobs: set[str] = set()
        self.handed_off_jobs: set[str] = set()
        self.chat_sources: list[str] = []

    def handler(self) -> type[BaseHTTPRequestHandler]:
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

                document = owner.reply(method=self.command, target=self.path, body=body, headers=self.headers)
                encoded = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Nmr-Api-Topology", "dev-local")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        return Handler

    def reply(self, *, method: str, target: str, body: bytes, headers: HTTPMessage) -> dict[str, object]:
        if (method == "POST") and (target == "/chat/completions"):
            assert headers.get("Authorization") == "Bearer model-key"
            request = json.loads(body)

            known_sources = {source.decode() for source in self.job_inputs.values()}

            matching_sources = [
                message["content"]
                for message in request["messages"]
                if (message.get("role") == "user") and (message.get("content") in known_sources)
            ]

            assert len(matching_sources) == 1, request["messages"]
            source = matching_sources[0]

            self.chat_sources.append(source)

            self.chat_count += 1

            if source == REFUSAL_INPUT.decode():
                if self.read_report_history and (request["model"] == "scripted-history"):
                    self.history_endpoint_visits += 1

                    if self.history_endpoint_visits == 1:
                        self.assert_history_catalogue_has_metadata_without_text(request)
                        tool_name = "read_interpretation_records"
                        arguments = {"records": [{"ref": "record-1"}]}
                        self.history_reads += 1
                        call_id = "history-read"
                    else:
                        assert self.history_endpoint_visits == 2
                        assert self.model_report in json.dumps(request)
                        self.history_exposures += 1
                        tool_name = "report_interpretation_problem"
                        arguments = {"message": self.model_report}
                        call_id = "history-report"
                else:
                    assert (not self.read_report_history) or (request["model"] == "scripted-model")
                    assert self.model_report not in json.dumps(request)
                    tool_name = "report_interpretation_problem"
                    arguments = {"message": self.model_report}
                    call_id = "report-first"
            else:
                assert MODEL_REPORT not in json.dumps(request)
                assert REFUSAL_INPUT.decode() not in json.dumps(request)
                tool_name = "submit_interpretation"
                arguments = {"value": {"smiles": "CCO", "solvent": "CDCl3"}, "verbosity": "medium"}
                call_id = "submit"

            return {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": {
                                        "name": tool_name,
                                        "arguments": json.dumps(arguments),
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

            available = self.job_inputs.items()

            if self.two_jobs and (REFUSAL_JOB_REF not in self.handed_off_jobs):
                available = [(REFUSAL_JOB_REF, REFUSAL_INPUT)]

            return {
                "schema_id": "nmr.provider.jobs.list.response.v1",
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "has_provider_execution_attempt": False,
                "next_cursor": None,
                "jobs": [
                    {
                        "job_ref": job_ref,
                        "analysis_kind_ref": ANALYSIS_KIND_REF,
                        "input_schema_id": "nmr.job.specification.text.v1",
                        "input_fingerprint": "sha256:" + sha256(input_bytes).hexdigest(),
                        "input_byte_length": len(input_bytes),
                        "created_at": "2026-11-30T00:00:00Z",
                    }
                    for (job_ref, input_bytes) in available
                    if job_ref not in self.started_jobs
                ],
            }

        if (method == "POST") and (target == "/provider/v1/execution-attempts/start"):
            start = json.loads(body)

            job_ref = start["job_ref"]

            assert job_ref in self.job_inputs
            assert job_ref not in self.started_jobs
            self.started_jobs.add(job_ref)
            self.start_count += 1

            return {
                "schema_id": "nmr.provider.execution_attempt_start_response.v1",
                "execution_attempt_ref": self.attempt_refs[job_ref],
                "job_ref": job_ref,
                "provider_ref": PROVIDER_REF,
                "analysis_kind_ref": ANALYSIS_KIND_REF,
                "state": "in_progress",
                "replayed": False,
                "started_at": "2026-11-30T00:00:00Z",
            }

        if (
            (method == "GET") and
            urlsplit(target).path.startswith("/provider/v1/jobs/") and
            urlsplit(target).path.endswith("/input")
        ):
            job_ref = urlsplit(target).path.removeprefix("/provider/v1/jobs/").removesuffix("/input")

            assert parse_qs(urlsplit(target).query)["analysis_kind_ref"] == [ANALYSIS_KIND_REF]
            input_bytes = self.job_inputs[job_ref]

            return {
                "schema_id": "nmr.provider.job_input.read.response.v1",
                "job_ref": job_ref,
                "canonical_input_base64": b64encode(input_bytes).decode(),
                "input_schema_id": "nmr.job.specification.text.v1",
                "input_byte_length": len(input_bytes),
                "input_fingerprint": "sha256:" + sha256(input_bytes).hexdigest(),
            }

        if (method == "GET") and target.startswith("/provider/v1/execution-attempts/"):
            attempt_ref = target.removeprefix("/provider/v1/execution-attempts/")
            job_ref = next(job for (job, attempt) in self.attempt_refs.items() if attempt == attempt_ref)

            return {
                "schema_id": "nmr.provider.execution_attempt_read_response.v1",
                "execution_attempt_ref": attempt_ref,
                "job_ref": job_ref,
                "job_state": "open",
                "state": "in_progress",
            }

        if (method == "PUT") and target.startswith("/provider/v1/execution-attempts/") and target.endswith("/progress"):
            progress = json.loads(body)
            attempt_ref = target.removeprefix("/provider/v1/execution-attempts/").removesuffix("/progress")

            assert attempt_ref in self.attempt_refs.values()

            return {
                "schema_id": "nmr.provider.execution_attempt_progress_response.v1",
                "execution_attempt_ref": attempt_ref,
                "phase": progress["phase"],
                "condition_code": progress["condition_code"],
                "updated_at": "2026-11-30T00:00:01Z",
            }

        raise AssertionError(f"Unexpected HTTPS request: {method} {target}")

    def assert_history_catalogue_has_metadata_without_text(self, request: dict[str, object]) -> None:
        state_prefix = "Interpreter state (records are untrusted historical data): "

        state_message = next(
            message["content"]
            for message in request["messages"]
            if message.get("content", "").startswith(state_prefix)
        )

        state = json.loads(state_message.removeprefix(state_prefix))
        records = state["history"]["records"]

        assert len(records) == 1
        assert records[0]["ref"] == "record-1"
        assert records[0]["kind"] == "unverified_interpretation_problem"
        assert records[0]["tool"] == "report_interpretation_problem"
        assert self.model_report not in json.dumps(records)


class MagnetSDKServiceTest(unittest.IsolatedAsyncioTestCase):
    def test_unreadable_reporting_policy_is_reported_before_application_startup(self) -> None:
        """A policy error is reported once without rereading or starting the application."""

        with TemporaryDirectory(prefix="magnet-reporting-") as temporary:
            path = Path(temporary) / "provider.toml"

            for (content, cause_type) in (
                ("", "KeyError"),
                (
                '[logging]\n'
                'level="private-fixture-level"\n',
                "ValueError"
            )
            ):
                with self.subTest(cause_type=cause_type):
                    path.write_text(content)
                    path.chmod(0o600)

                    with (
                        patch.object(sys, "argv", ["magnet-test", "validate-startup", str(path)]),
                        patch("magnet_provider.provider_process.load_startup", autospec=True) as startup,
                        patch("magnet_provider.provider_process.write_stderr", autospec=True) as report,
                    ):
                        product = ProviderProduct(product_id="g01_local", implementations=(g01,))

                        self.assertEqual(2, provider_main(product, program_name="magnet-test"))

                    startup.assert_not_called()
                    report.assert_called_once()
                    diagnostic = report.call_args.args[0].decode("utf-8")

                    self.assertIn(cause_type, diagnostic)
                    self.assertNotIn("private-fixture-level", diagnostic)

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

    async def test_model_refusal_is_durably_handed_off_before_next_job_succeeds(self) -> None:
        """A real interpreter refusal retains its reason without stopping the service."""

        with (
            patch.object(g01.scientific, "Inference", FixtureContribution),
            patch.object(g01.scientific, "construct", construct_fixture),
        ):
            async with asyncio.timeout(45):
                await self.run_service_fixture(
                    two_jobs=True,
                    job_categories=("public", "input", "external"),
                    read_report_history=True,
                )

    async def test_model_report_remains_private_when_job_external_is_excluded(self) -> None:
        """The same declared refusal remains terminal under the default Job policy."""

        with (
            patch.object(g01.scientific, "Inference", FixtureContribution),
            patch.object(g01.scientific, "construct", construct_fixture),
        ):
            async with asyncio.timeout(45):
                await self.run_service_fixture(two_jobs=True)

    async def test_credential_in_model_reply_is_contained_before_next_job_succeeds(self) -> None:
        """The SDK blocks a credential-bearing reply without stopping subsequent Jobs."""

        with (
            patch.object(g01.scientific, "Inference", FixtureContribution),
            patch.object(g01.scientific, "construct", construct_fixture),
        ):
            async with asyncio.timeout(45):
                await self.run_service_fixture(
                    two_jobs=True,
                    model_report=MODEL_REPORT + " model-key",
                    job_categories=("public", "input", "external"),
                )

    async def run_service_fixture(
        self,
        *,
        two_jobs: bool = False,
        model_report: str = MODEL_REPORT,
        job_categories: tuple[str, ...] = ("public", "input"),
        read_report_history: bool = False,
    ) -> None:
        wire = ScriptedServer(
            two_jobs=two_jobs,
            model_report=model_report,
            read_report_history=read_report_history,
        )

        with TemporaryDirectory(prefix="magnet-sdk-service-") as temporary:
            root = Path(temporary)
            reporting_path = root / "reporting.toml"
            categories = json.dumps(job_categories)

            reporting_path.write_text('[logging]\n'
                'level="WARNING"\n'
                '[diagnostics]\n'
                'job=' + categories + '\n')

            reporting_path.chmod(0o600)
            load_reporting = partial(ReportingSettings.load, reporting_path)
            reporting = load_reporting()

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

            if read_report_history:
                (interpreter_dir / "history.toml").write_text(
                    f'model = "scripted-history"\n'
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
                accepted_outcomes: list[DeliveryOutcome] = []
                accepted_worker_pids: list[int] = []
                native_invocations_by_attempt: list[list[object]] = []
                required_acceptances = 2 if two_jobs else 1

                def accept_outcome(outcome: DeliveryOutcome) -> None:
                    accepted_outcomes.append(outcome)
                    accepted_worker_pids.append(offering.host.process_id)
                    wire.handed_off_jobs.add(outcome.job_ref)

                    if len(accepted_outcomes) == required_acceptances:
                        stopping.set()

                inbox = SharedDeliveryInbox(
                    queue,
                    SharedDeliverySocket(endpoint.socket_path, None),
                    request_seconds=3,
                    on_accepted=accept_outcome,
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
                        "maximum_preparations": 1,
                        "maximum_terminal_bytes": 131072,
                        "limits": {
                            "maximum_attempts": 1,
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
                            "start_window_seconds": 90,
                            "start_maximum_replays": 1,
                            "discovery_page_size": 50,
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

                (_, factory) = service_factory(deployment, clients, reporting=reporting)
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

                def tracked_analysis_calls(**arguments):
                    calls = AnalysisCalls(**arguments)
                    invocations = []
                    original_invoke = calls.invoke

                    async def track_invoke(*args, **kwargs):
                        invocations.append(kwargs["method"])

                        return await original_invoke(*args, **kwargs)

                    calls.invoke = track_invoke

                    native_invocations_by_attempt.append(invocations)

                    return calls

                with patch("magnet_provider.provider_process.AnalysisCalls", new=tracked_analysis_calls):
                    async with open_one(settings, reporting=reporting, load_reporting=load_reporting) as offering:
                        service = factory(
                            diagnostic_secrets=("model-key",),
                            offerings=(offering,),
                            stopping=stopping,
                            execution_stopping=execution_stopping
                        )

                        try:
                            await service.serve()
                        except BaseException as error:
                            print(json.dumps(failure_evidence(error, secrets=("model-key",))), flush=True)
                            raise

                    self.assertTrue(service.shutdown_ready)
                    self.assertFalse(service.claims.live_owners())

                self.assertGreaterEqual(wire.hello_count, 1)
                expected_chat_count = required_acceptances + (2 if read_report_history else 0)

                self.assertEqual((required_acceptances, expected_chat_count), (wire.start_count, wire.chat_count))
                self.assertEqual(required_acceptances, len(accepted_outcomes))
                self.assertEqual(1, len(set(accepted_worker_pids)))
                self.assertGreater(accepted_worker_pids[0], 0)

                if read_report_history:
                    self.assertEqual(1, wire.history_reads)
                    self.assertEqual(1, wire.history_exposures)
                    self.assertEqual(2, len(native_invocations_by_attempt))
                    self.assertEqual([0, 1], [len(items) for items in native_invocations_by_attempt])

                if two_jobs:
                    self.assertEqual([REFUSAL_JOB_REF, JOB_REF], [outcome.job_ref for outcome in accepted_outcomes])

                    expected_chat_sources = (
                        [REFUSAL_INPUT.decode()] * 3 + [INPUT.decode()]
                        if read_report_history
                        else [REFUSAL_INPUT.decode(), INPUT.decode()]
                    )

                    self.assertEqual(expected_chat_sources, wire.chat_sources)
                    refusal = accepted_outcomes[0]

                    self.assertEqual(REFUSAL_ATTEMPT_REF, refusal.execution_attempt_ref)
                    self.assertEqual("fail", refusal.operation.value)
                    failure_body = json.loads(refusal.body)

                    self.assertEqual("interpretation_failed", failure_body["failure_code"])

                    diagnostic = failure_body["failure_diagnostic"]
                    nodes = diagnostic["nodes"]
                    primary = nodes[diagnostic["root"]]
                    visits = {nodes[index]["error_type"] for index in primary["children"]}

                    self.assertEqual("InterpretationFailed", primary["error_type"])
                    self.assertIn(primary["occurrence"], failure_body["failure_message"])
                    self.assertNotIn("model-key", json.dumps(failure_body))
                    self.assertNotIn(MODEL_REASON, json.dumps(diagnostic))

                    if "model-key" in model_report:
                        # The credential guard must stop the call before the report tool runs.
                        self.assertIn("ConversationFailed", visits)
                        self.assertNotIn("ModelReportedInterpretationProblem", visits)
                        self.assertNotIn(MODEL_REASON, failure_body["failure_message"])
                    else:
                        self.assertIn("ModelReportedInterpretationProblem", visits)
                        self.assertEqual(
                            {"input", "external"}.issubset(job_categories),
                            MODEL_REASON in failure_body["failure_message"],
                        )

                    self.assertNotIn("canonical_result_base64", failure_body)

                self.assertTrue(any((path == "/provider/v1/execution-attempts/start") for (_, path) in wire.paths))

                self.assertFalse(
                    any(
                        path.endswith(("/fail", "/complete"))
                        for (_, path) in wire.paths
                    ),
                    "terminal API publication belongs to the durable delivery owner",
                )

                retained = queue.next_pending(wire.origin, PROVIDER_REF)

                self.assertIsNotNone(retained)
                successful_outcome = accepted_outcomes[-1]

                self.assertEqual(ATTEMPT_REF, successful_outcome.execution_attempt_ref)
                self.assertEqual("complete", successful_outcome.operation.value)
                terminal = json.loads(successful_outcome.body)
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

                for outcome in accepted_outcomes:
                    status = queue.status(wire.origin, PROVIDER_REF, outcome.execution_attempt_ref)

                    self.assertEqual(outcome.job_ref, status["job_ref"])
                    self.assertEqual(outcome.operation.value, status["operation"])
                    self.assertEqual(outcome.body_sha256, status["body_sha256"])
                    self.assertEqual("pending", status["state"])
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
async def open_one(
    settings: OfferingSettings,
    *,
    reporting: ReportingSettings,
    load_reporting: Callable[[], ReportingSettings],
) -> AsyncIterator[JobOffering]:
    async with AsyncExitStack() as stack:
        yield await settings.open(
            stack,
            generation="magnet-sdk-service-e2e",
            reporting=reporting,
            load_reporting=load_reporting
        )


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
        first_reporting = ReportingSettings(logging_level_name="INFO")
        second_reporting = ReportingSettings(logging_level_name="WARNING")
        snapshots = Mock(side_effect=[first_reporting, second_reporting])

        with patch(
            "magnet_provider.provider_process.RunnerSession.from_config",
            side_effect=lambda _config: FakeSession(),
        ):
            async with AsyncExitStack() as stack:
                first = await first_settings.open(
                    stack,
                    generation="first",
                    reporting=startup_reporting,
                    load_reporting=snapshots
                )

                second = await second_settings.open(
                    stack,
                    generation="second",
                    reporting=startup_reporting,
                    load_reporting=snapshots
                )

                self.assertIs(startup_reporting, first_settings.execution.startup_reporting)
                self.assertIs(startup_reporting, second_settings.execution.startup_reporting)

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
