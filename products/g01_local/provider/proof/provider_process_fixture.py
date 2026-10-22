"""Assert G01 provider delivery against private HTTPS peers and real inference.

Copy the default product's ephemeral trust and canonical API-exchange seams,
with a private scripted HTTP interpreter. This peer supplies two authored Jobs and accepts only
the corresponding prediction and fixed loaded-model rejection, or an opt-in
output fault followed by a prediction from a replacement runner, or durable
terminal replay after a lost response and provider process loss. It checks the
signed request header class, not cryptographic signature verification, numerical
accuracy, power-loss durability or changed-artifact replacement. Captured inputs,
results and generated keys stay out of fixture logs and committed artifacts.
"""

from __future__ import annotations

import argparse
from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import socket
import ssl
import threading
import time
from urllib.parse import parse_qsl, unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID

from magnet_provider.analysis_contract import AnalysisFailed
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID, ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    prepare_attempt_complete, prepare_attempt_fail,
    restore_attempt_complete, parse_attempt_complete_response,
)
from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID, AttemptProgressPhase, prepare_attempt_progress,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.attempt_start import ATTEMPT_START_RESPONSE_SCHEMA_ID, prepare_attempt_start
from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID,
    MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS, render_execution_attempt_inventory_query,
)
from magnet_provider.job_feed import JOBS_LIST_RESPONSE_SCHEMA_ID
from magnet_provider.job_input import JOB_INPUT_READ_RESPONSE_SCHEMA_ID, JOB_INPUT_SCHEMA_ID
from magnet_provider.provider_hello import (
    PROVIDER_HELLO_RESPONSE_SCHEMA_ID, ProviderHelloAnalysisOffering, prepare_provider_hello,
)
from magnet_provider.terminal_outbox import TerminalOutbox
from magnet_provider._nmr_api_failures import terminal_report_condition
from magnet_provider_bindings.g_01_nmr_forward.binding import IMPLEMENTATION
from magnet_provider_bindings.g_01_nmr_forward.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.g_01_nmr_forward.processor import RESULT_SCHEMA_ID


_PROVIDER_REF = "provider:g01-local-proof"
_CREDENTIAL_REF = "credential:run-g01-local-proof-ed25519"
_PRIVATE_MARKER = "private-g01-rejection-marker"
_MODEL_REJECTION_DIAGNOSTIC = (
    "ForwardInference: cannot predict: the molecular input could not be projected or encoded for this model."
)
_PROJECTION_FAILURE_DIAGNOSTIC = "Cannot return NMR predictions: a predicted value is not a number (NaN) or is infinite."
_STARTED_AT = "2026-07-17T01:00:03Z"
_COMMITTED_AT = "2026-07-17T01:00:04Z"
_DISPLAY_NAME = "Local G01 proof"
_DESCRIPTION = "Private checkpoint-backed G01 fixture"
_EXPECTED_PROGRESS = ((AttemptProgressPhase.PREPARING, None), (AttemptProgressPhase.RUNNING, None))
_REPLAY_JOB = "job:g01-terminal-replay"
_NEXT_JOB = "job:g01-after-terminal-replay"
_REPLAY_ATTEMPT = "execution_attempt:sha256:" + "5" * 64
_NEXT_ATTEMPT = "execution_attempt:sha256:" + "6" * 64
_START_JOB = "job:g01-start-replay"
_AFTER_START_JOB = "job:g01-after-start-replay"


class _Scenario(Enum):
    NOMINAL = "nominal"
    PROJECTION_RECOVERY = "projection-recovery"
    TERMINAL_REPLAY = "terminal-replay"
    START_REPLAY = "start-replay"
    NAMED_REPLACEMENT = "named-replacement"


@dataclass(frozen=True)
class _CommittedCompletion:
    """Keep original private replay evidence together, without logging it."""

    body: bytes
    signature_input: str
    signature: str
    receipt: dict


@dataclass(frozen=True)
class _CommittedStart:
    """Retain the one admitted start request and its original receipt privately."""

    body: bytes
    signature_input: str
    signature: str
    receipt: dict


class _StartReplayPhase(Enum):
    COMMITTED = "committed"
    WAITING = "waiting"
    RECEIPT_SENT = "receipt-sent"


@dataclass
class _StartReplay:
    """Own the sole replay claim while its response wait releases the peer lock."""

    committed: _CommittedStart
    phase: _StartReplayPhase = _StartReplayPhase.COMMITTED


def _require_fresh_signature(original_input, original_signature, headers):
    """Check adapter-owned nonce/header freshness, not cryptographic validity."""

    original = re.findall(r'nonce="([A-Za-z0-9_-]{22})"', original_input)
    fresh = re.findall(r'nonce="([A-Za-z0-9_-]{22})"', headers["Signature-Input"])
    if (len(original) != 1 or len(fresh) != 1 or original == fresh
            or headers["Signature-Input"] == original_input
            or headers["Signature"] == original_signature):
        raise ValueError("replay_signature_not_fresh")


def _write(path: Path, content: bytes, *, mode: int = 0o600) -> None:
    """Write generated fixture material only below the supplied private root."""

    path.write_bytes(content)
    path.chmod(mode)


def _initialize(output: Path) -> None:
    """Generate run-local trust and configuration, never production credentials."""

    output.mkdir(mode=0o700, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Cannot initialize G01 proof material: the output directory must be empty.")
    provider, peer = output / "provider", output / "peer"
    provider.mkdir(mode=0o700)
    peer.mkdir(mode=0o700)
    (provider / "secrets").mkdir(mode=0o700)
    implementations = provider / "implementations"
    implementations.mkdir(mode=0o700)
    signing_key = ed25519.Ed25519PrivateKey.generate()
    _write(provider / "provider.signing.private.json", canonical_json_bytes({
        "algorithm": "ed25519", "credential_ref": _CREDENTIAL_REF,
        "principal_ref": _PROVIDER_REF, "profile": "run",
        "private_key_pkcs8_pem": signing_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii"),
        "public_key_spki_der_b64": b64encode(signing_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
        )).decode("ascii"),
        "schema_id": "nmr.provider.private_signing_credential.v1",
    }) + b"\n")
    _write(provider / "provider.toml", (
        'schema_id = "magnet.provider.process.config.v1-5"\nproduct_id = "g01_local"\n\n'
        '[signing_identity]\nprofile = "run"\n'
        f'provider_ref = "{_PROVIDER_REF}"\ncredential_ref = "{_CREDENTIAL_REF}"\n\n'
        '[server_a]\norigin = "https://fixture:8443"\nhttp_io_timeout_seconds = 30\n'
        'tls_ca_certificate_path = "/run/config/magnet-provider/server-a-ca.crt"\n\n'
        '[shutdown]\ndrain_timeout_seconds = 330\n\n'
        f'[hello]\ndisplay_name = "{_DISPLAY_NAME}"\ndescription = "{_DESCRIPTION}"\n'
        'publication_interval_seconds = 60\n\n'
        '[attempt_reconciliation]\npoll_interval_seconds = 12\n\n'
        '[implementations.g01]\noperational_poll_interval_seconds = 1\n\n'
        '[implementations.g01.run_generation]\nid = "g01-local-proof"\n'
        'not_before = 2026-07-17T00:00:00Z\nnot_after = 2026-07-18T00:00:00Z\n\n'
        '[implementations.g01.feed]\npage_size = 10\nmaximum_pages = 2\n\n'
        '[implementations.g01.attempt_observation]\nmaximum_gap_seconds = 45\n\n'
        '[implementations.g01.analysis_unavailable]\ninitial_retry_interval_seconds = 1\n'
        'maximum_retry_interval_seconds = 4\n'
    ).encode("utf-8"))
    _write(implementations / "g01.toml", (
        'schema_id = "magnet.provider.binding.g01.config.v2"\n\n[runner]\n'
        'startup_timeout_seconds = 45\nrequest_timeout_seconds = 180\n'
        '\n[interpreter]\nrequest_timeout_seconds = 90\nturn_timeout_seconds = 190\n'
        'interpretation_timeout_seconds = 900\n'
        'endpoint_config_directory = "/run/secrets/magnet-provider/implementations/g01/openai-chat-completions.d"\n'
    ).encode("ascii"))
    endpoint_directory = provider / "secrets/g01/openai-chat-completions.d"
    endpoint_directory.mkdir(parents=True, mode=0o700)
    _write(endpoint_directory / "00-fixture.toml", (
        'id = "g01-local-proof"\nbase_url = "http://fixture:8080/v1"\n'
        'api_key = "fixture-g01"\nmodel = "scripted-g01"\n'
    ).encode("ascii"))
    _write_tls_material(peer=peer, provider=provider)


def _write_tls_material(*, peer: Path, provider: Path) -> None:
    """Copy the default proof's one-day CA/server pairing for private HTTPS."""

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "g01-local-proof")])
    now = datetime.now(UTC)
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .sign(ca_key, hashes.SHA256()))
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    server = (x509.CertificateBuilder().subject_name(server_name).issuer_name(name)
              .public_key(server_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([
                  x509.DNSName("fixture"), x509.DNSName("nmr.localhost"),
                  x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
              ]), critical=False).sign(ca_key, hashes.SHA256()))
    _write(peer / "server.crt", server.public_bytes(serialization.Encoding.PEM))
    _write(peer / "server.key", server_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    _write(provider / "server-a-ca.crt", ca.public_bytes(serialization.Encoding.PEM))


@dataclass
class _Attempt:
    """Retain committed API state separately from evidence of receipt sending."""

    provider_attempt_key: str
    state: str = "in_progress"
    progress: list = field(default_factory=list)
    receipt_sent: bool = False


@dataclass
class _Job:
    """Supply authored input; prediction/rejection is performed by the real runner."""

    job_ref: str
    attempt_ref: str
    created_at: str
    job_input: dict
    attempt: _Attempt | None = None

    @property
    def model_input(self) -> dict:
        return {"smiles": self.job_input["smiles"],
                "h_solvent": self.job_input["solvent"],
                "c_solvent": self.job_input["solvent"]}

    @property
    def raw_input(self) -> bytes:
        return f'SMILES: {self.job_input["smiles"]}\nSolvent: {self.job_input["solvent"]}\n'.encode("utf-8")

    @property
    def fingerprint(self) -> str:
        return "sha256:" + sha256(self.raw_input).hexdigest()


class _Server(ThreadingHTTPServer):
    """Serialize peer state while allowing independent provider HTTP channels."""

    daemon_threads = True

    def __init__(self, address, *, scenario=_Scenario.NOMINAL, directory: Path | None = None):
        super().__init__(address, _Handler)
        self.lock = threading.RLock()
        self.start_replay_condition = threading.Condition(self.lock)
        self.jobs = (
            _Job("job:g01-prediction", "execution_attempt:sha256:" + "1" * 64,
                 "2026-07-17T01:00:02Z", {"smiles": "CCO", "solvent": "CDCl3"}),
            _Job("job:g01-rejection", "execution_attempt:sha256:" + "2" * 64,
                 "2026-07-17T01:00:01Z", {"smiles": _PRIVATE_MARKER, "solvent": "CDCl3"}),
        )
        self.scenario = scenario
        self.directory = directory
        self.committed_completion: _CommittedCompletion | None = None
        self.start_replay: _StartReplay | None = None
        if scenario is _Scenario.PROJECTION_RECOVERY:
            self.jobs = (
                _Job("job:g01-output-fault", "execution_attempt:sha256:" + "3" * 64,
                     "2026-07-17T01:00:02Z", {"smiles": "CCO", "solvent": "CDCl3"}),
                _Job("job:g01-replacement-prediction", "execution_attempt:sha256:" + "4" * 64,
                     "2026-07-17T01:00:01Z", {"smiles": "CO", "solvent": "CDCl3"}),
            )
        elif scenario is _Scenario.TERMINAL_REPLAY:
            self.jobs = (
                _Job(_REPLAY_JOB, _REPLAY_ATTEMPT, "2026-07-17T01:00:02Z",
                     {"smiles": "CCO", "solvent": "CDCl3"}),
                _Job(_NEXT_JOB, _NEXT_ATTEMPT, "2026-07-17T01:00:01Z",
                     {"smiles": "CO", "solvent": "CDCl3"}),
            )
        elif scenario is _Scenario.START_REPLAY:
            self.jobs = (
                _Job(_START_JOB, "execution_attempt:sha256:" + "7" * 64, "2026-07-17T01:00:02Z",
                     {"smiles": "CCO", "solvent": "CDCl3"}),
                _Job(_AFTER_START_JOB, "execution_attempt:sha256:" + "8" * 64, "2026-07-17T01:00:01Z",
                     {"smiles": "CO", "solvent": "CDCl3"}),
            )
        elif scenario is _Scenario.NAMED_REPLACEMENT:
            # Keep input fixed across distinct Jobs: replacement evidence must
            # not conflate a changed artifact with a changed molecular request.
            job_input = {"smiles": "CCO", "solvent": "CDCl3"}
            self.jobs = (
                _Job("job:g01-before-artifact-replacement", "execution_attempt:sha256:" + "9" * 64,
                     "2026-07-17T01:00:02Z", job_input.copy()),
                _Job("job:g01-after-artifact-replacement", "execution_attempt:sha256:" + "a" * 64,
                     "2026-07-17T01:00:01Z", job_input.copy()),
            )
        self.hello_observed = False
        self.feed_views: list[bool] = []
        self.failure: str | None = None
        self.completed = False
        self.named_first_job_quiescent = False

    def visible(self, job: _Job) -> bool:
        """Keep the next Job pending until receipt sending and scenario release.

        The host removes the precreated hold after the scenario's prerequisite
        checks. Receipt sending is not journal persistence.
        """

        if self.scenario is _Scenario.NOMINAL or job is self.jobs[0]:
            return True
        first = self.jobs[0].attempt
        if self.scenario is _Scenario.PROJECTION_RECOVERY:
            state, hold = "failed", "replacement.hold"
        else:
            state, hold = "succeeded", "next-job.hold"
        return (first is not None and first.state == state and first.receipt_sent
                and not (self.directory / hold).exists())

    def fail(self, reason: str) -> None:
        """Stop with a fixed assertion classification, without echoing payloads."""

        with self.lock:
            self.failure = self.failure or reason
        threading.Thread(target=self.shutdown, daemon=True).start()

    def finish_after_feed(self, attempted_view: bool) -> None:
        """Require a later empty feed after both terminal responses were sent.

        The provider traverses attempted Jobs only at startup, then permanently
        switches to unattempted Jobs (analysis_lane_service.py:352-405). A later
        attempted view would never arrive. This observation is not evidence of
        provider journal persistence; the host subsequently proves clean drain.
        """

        if (self.scenario is _Scenario.NAMED_REPLACEMENT and not attempted_view
                and self.hello_observed and self.failure is None
                and not self.named_first_job_quiescent
                and self.jobs[0].attempt is not None
                and self.jobs[0].attempt.state == "succeeded" and self.jobs[0].attempt.receipt_sent
                and (self.directory / "next-job.hold").exists()):
            # The successful first Job is filtered out and the held second is
            # invisible, so this feed is empty. Keep serving through replacement.
            self.named_first_job_quiescent = True
            print("event=named_first_job_quiescent", flush=True)
        if (not attempted_view and self.hello_observed and self.failure is None
                and all(job.attempt is not None and job.attempt.receipt_sent for job in self.jobs)):
            self.completed = True
            threading.Thread(target=self.shutdown, daemon=True).start()


class _Handler(BaseHTTPRequestHandler):
    """Validate only the provider API exchanges exercised by this fixed scenario."""

    server: _Server

    def setup(self):
        """Bound stalled fixture-client reads without granting an external peer."""
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *args):
        # HTTP paths and bodies are not an operator diagnostic surface.
        pass

    def _send_json(self, value):
        """Send one complete canonical receipt; propagate an uncertain write."""
        raw = canonical_json_bytes(value)
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_status(self, status):
        """Send a bounded transport refusal without echoing request evidence."""

        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"")

    def _reject(self, reason):
        """Record only a fixed assertion reason and stop, without an error echo."""
        self.server.fail(reason)
        self.send_response(500)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _signature(self, *, body=False):
        """Require the signed-request class, not a second cryptographic verifier."""
        # RFC 9421 verifier parity is owned by upstream contract tests, not this peer.
        required = {"Host", "Signature", "Signature-Input"}
        if body:
            required |= {"Content-Digest", "Content-Type"}
        if any(not self.headers.get(name) for name in required):
            raise ValueError("missing_signed_request_headers")

    def _body(self):
        """Read at most 2 MiB exactly before canonical parsing; expose no payload."""
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 2 * 1024 * 1024:
            raise ValueError("body_length")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("incomplete_body")
        return raw, parse_canonical_json_bytes(raw)

    def _job(self, ref, *, attempt=False):
        for job in self.server.jobs:
            if ref == (job.attempt_ref if attempt else job.job_ref):
                return job
        raise ValueError("unexpected_job_or_attempt")

    def do_GET(self):
        """Serve coherent input/lifecycle views and finish after feed quiescence."""
        try:
            self._signature()
            target = urlsplit(self.path)
            path = unquote(target.path)
            with self.server.lock:
                if path == "/provider/v1/jobs":
                    attempted = self._feed(target.query)
                    self.server.finish_after_feed(attempted)
                    return
                if path == "/provider/v1/execution-attempts":
                    expected = render_execution_attempt_inventory_query(limit=MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS).decode("ascii")
                    if target.query != expected:
                        raise ValueError("inventory_query")
                    self._send_json({
                        "schema_id": EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID,
                        "next_cursor": None,
                        "attempts": [{
                            "analysis_kind_ref": ANALYSIS_KIND_REF, "execution_attempt_ref": job.attempt_ref,
                            "job_ref": job.job_ref, "provider_attempt_key": job.attempt.provider_attempt_key,
                            "started_at": _STARTED_AT, "state": "in_progress",
                        } for job in self.server.jobs if job.attempt is not None and job.attempt.state == "in_progress"],
                    })
                    return
                job = self._job(path.split("/")[-2] if path.endswith("/input") else path.split("/")[-1],
                                attempt=not path.endswith("/input"))
                if path == f"/provider/v1/jobs/{job.job_ref}/input":
                    self._send_json({
                        "schema_id": JOB_INPUT_READ_RESPONSE_SCHEMA_ID, "job_ref": job.job_ref,
                        "canonical_input_base64": b64encode(job.raw_input).decode("ascii"),
                        "input_byte_length": len(job.raw_input), "input_fingerprint": job.fingerprint,
                        "input_schema_id": JOB_INPUT_SCHEMA_ID,
                    })
                    return
                if path == f"/provider/v1/execution-attempts/{job.attempt_ref}" and job.attempt is not None:
                    self._send_json({
                        "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID, "execution_attempt_ref": job.attempt_ref,
                        "job_ref": job.job_ref, "state": job.attempt.state,
                        "job_state": "open" if job.attempt.state == "in_progress" else "closed",
                    })
                    return
                raise ValueError("get_target")
        except Exception:
            # This is an assertion peer: one safe failure replaces arbitrary
            # request/parser/runner details, including the private input marker.
            self._reject("invalid_get")

    def _feed(self, raw_query):
        """Return descending nonterminal Jobs in the requested ownership view."""
        pairs = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True)
        query = dict(pairs)
        if (len(pairs) != 3 or len(query) != 3 or query.get("analysis_kind_ref") != ANALYSIS_KIND_REF
                or query.get("limit") != "10" or query.get("has_provider_execution_attempt") not in {"true", "false"}):
            raise ValueError("feed_query")
        attempted = query["has_provider_execution_attempt"] == "true"
        if len(self.server.feed_views) < 2 and attempted != (len(self.server.feed_views) == 0):
            raise ValueError("initial_feed_view_order")
        self.server.feed_views.append(attempted)
        self._send_json({
            "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID, "analysis_kind_ref": ANALYSIS_KIND_REF,
            "has_provider_execution_attempt": attempted, "next_cursor": None,
            "jobs": [{
                "analysis_kind_ref": ANALYSIS_KIND_REF, "job_ref": job.job_ref,
                "created_at": job.created_at, "input_byte_length": len(job.raw_input),
                "input_fingerprint": job.fingerprint, "input_schema_id": JOB_INPUT_SCHEMA_ID,
            } for job in self.server.jobs if self.server.visible(job) and (job.attempt is not None) == attempted
                     and (job.attempt is None or job.attempt.state == "in_progress")],
        })
        return attempted

    def do_POST(self):
        """Accept exact hello/start/terminal commands without claiming journal persistence."""
        try:
            self._signature(body=True)
            raw, document = self._body()
            path = urlsplit(self.path).path
            with self.server.lock:
                if path == "/provider/v1/hello":
                    expected = prepare_provider_hello(
                        provider_ref=_PROVIDER_REF, display_name=_DISPLAY_NAME, description=_DESCRIPTION,
                        analysis_offerings=(ProviderHelloAnalysisOffering(
                            analysis_kind_ref=ANALYSIS_KIND_REF,
                            description=IMPLEMENTATION.hello_description_path.read_text(encoding="utf-8"),
                        ),),
                    )
                    if expected.canonical_body != raw:
                        raise ValueError("hello_offering")
                    self._send_json({"schema_id": PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
                                     "provider_ref": _PROVIDER_REF, "accepted_at": _STARTED_AT})
                    self.server.hello_observed = True
                    return
                if type(document) is not dict:
                    raise ValueError("post_shape")
                if path == "/provider/v1/execution-attempts/start":
                    self._start(raw, document)
                    return
                job = self._job(document.get("execution_attempt_ref"), attempt=True)
                if (self.server.scenario is _Scenario.TERMINAL_REPLAY
                        and job is self.server.jobs[0] and self.server.committed_completion is not None):
                    if path != "/provider/v1/execution-attempts/complete":
                        raise ValueError("replay_target")
                    self._replay_complete(job, raw)
                    return
                if job.attempt is None or job.attempt.state != "in_progress":
                    raise ValueError("terminal_attempt_state")
                if tuple(job.attempt.progress) != _EXPECTED_PROGRESS:
                    raise ValueError("terminal_progress")
                if path == "/provider/v1/execution-attempts/complete":
                    receipt = self._complete(job, raw, document)
                    if self.server.scenario is _Scenario.TERMINAL_REPLAY and job is self.server.jobs[0]:
                        self.server.committed_completion = _CommittedCompletion(
                            raw, self.headers["Signature-Input"], self.headers["Signature"], receipt,
                        )
                        self._send_status(502)
                        print(f"event=terminal_committed_without_receipt command_fingerprint=sha256:{sha256(raw).hexdigest()} command_byte_count={len(raw)}", flush=True)
                        return
                    self._send_json(receipt)
                elif path == "/provider/v1/execution-attempts/fail":
                    self._fail(job, raw, document)
                else:
                    raise ValueError("post_target")
                # Successful write means the receipt was sent, not that the
                # provider has persisted it. A later signed empty feed is still required.
                job.attempt.receipt_sent = True
                if self.server.scenario is _Scenario.PROJECTION_RECOVERY and job is self.server.jobs[0]:
                    print("event=failure_receipt_sent", flush=True)
                elif self.server.scenario is _Scenario.START_REPLAY and job is self.server.jobs[0]:
                    print("event=start_job_completion_receipt_sent", flush=True)
                elif self.server.scenario is _Scenario.NAMED_REPLACEMENT:
                    phase = "before" if job is self.server.jobs[0] else "after"
                    print(f"event=named_{phase}_replacement_receipt_sent", flush=True)
        except Exception:
            self._reject("invalid_post")

    def _start(self, raw, document):
        """Admit one Attempt; the start scenario can replay only its original request."""
        job = self._job(document.get("job_ref"))
        prepared = prepare_attempt_start(job_ref=job.job_ref, provider_ref=_PROVIDER_REF,
                                         provider_attempt_key=document.get("provider_attempt_key"))
        if prepared.canonical_body != raw or not self.server.visible(job):
            raise ValueError("nonfresh_start")
        if (self.server.scenario is _Scenario.START_REPLAY and job is self.server.jobs[0]
                and self.server.start_replay is not None):
            replay = self.server.start_replay
            if replay.phase is not _StartReplayPhase.COMMITTED or raw != replay.committed.body:
                raise ValueError("start_replay_changed_or_already_claimed")
            _require_fresh_signature(replay.committed.signature_input, replay.committed.signature, self.headers)
            # Claim before wait releases the RLock, so a concurrent third start
            # cannot enter this response slot. Do not send another 503: the
            # controller permits only one ambiguous-start replay (530-560).
            replay.phase = _StartReplayPhase.WAITING
            print("event=start_replay_waiting", flush=True)
            deadline = time.monotonic() + 20
            while (self.server.directory / "start-replay.hold").exists():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("start_replay_hold_timeout")
                self.server.start_replay_condition.wait(timeout=min(0.05, remaining))
            self._send_json({**replay.committed.receipt, "replayed": True})
            replay.phase = _StartReplayPhase.RECEIPT_SENT
            print("event=start_replay_receipt_sent", flush=True)
            return
        if job.attempt is not None:
            raise ValueError("nonfresh_start")
        job.attempt = _Attempt(prepared.provider_attempt_key)
        receipt = {
            "schema_id": ATTEMPT_START_RESPONSE_SCHEMA_ID, "analysis_kind_ref": ANALYSIS_KIND_REF,
            "execution_attempt_ref": job.attempt_ref, "job_ref": job.job_ref,
            "provider_ref": _PROVIDER_REF, "replayed": False, "started_at": _STARTED_AT, "state": "in_progress",
        }
        if self.server.scenario is _Scenario.START_REPLAY and job is self.server.jobs[0]:
            self.server.start_replay = _StartReplay(_CommittedStart(
                raw, self.headers["Signature-Input"], self.headers["Signature"], receipt,
            ))
            self._send_status(502)
            print("event=start_committed_without_receipt", flush=True)
            return
        self._send_json(receipt)

    def _complete(self, job, raw, document):
        """Commit the scenario's prediction with correlated input and both heads."""
        result = b64decode(document.get("canonical_result_base64"), validate=True)
        prepared = prepare_attempt_complete(execution_attempt_ref=job.attempt_ref,
                                           result_schema_id=document.get("result_schema_id"), canonical_result=result)
        value = parse_canonical_json_bytes(result)
        if self.server.scenario is _Scenario.PROJECTION_RECOVERY:
            prediction_jobs = (self.server.jobs[1],)
        elif self.server.scenario in {_Scenario.TERMINAL_REPLAY, _Scenario.START_REPLAY, _Scenario.NAMED_REPLACEMENT}:
            prediction_jobs = self.server.jobs
        else:
            prediction_jobs = (self.server.jobs[0],)
        if (job not in prediction_jobs or prepared.canonical_body != raw
                or prepared.result_schema_id != RESULT_SCHEMA_ID or type(value) is not dict
                or value.get("model_input") != job.model_input
                or value.get("provider_attempt_key") != job.attempt.provider_attempt_key
                or value.get("schema_id") != RESULT_SCHEMA_ID):
            raise ValueError("prediction_delivery")
        prediction = value.get("prediction")
        if (type(prediction) is not dict or not prediction.get("projected_atom_mapped_cxsmiles")
                or not prediction.get("h_atom_indices") or not prediction.get("c_atom_indices")):
            raise ValueError("prediction_heads_or_correspondence")
        fingerprint = "sha256:" + sha256(result).hexdigest()
        result_ref = "analysis_result:sha256:" + sha256(canonical_json_bytes({
            "execution_attempt_ref": job.attempt_ref, "result_fingerprint": fingerprint,
            "result_schema_id": RESULT_SCHEMA_ID,
        })).hexdigest()
        job.attempt.state = "succeeded"
        return {
            "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID, "analysis_result_ref": result_ref,
            "execution_attempt_ref": job.attempt_ref, "result_byte_length": len(result),
            "result_fingerprint": fingerprint, "result_schema_id": RESULT_SCHEMA_ID,
            "committed_at": _COMMITTED_AT, "replayed": False,
        }

    def _replay_complete(self, job, raw):
        """Replay the existing commit, never recompute or admit another key."""

        committed = self.server.committed_completion
        if raw != committed.body:
            raise ValueError("replay_body_changed")
        if (self.server.directory / "terminal-replay.hold").exists():
            self._send_status(503)
            print("event=terminal_replay_held", flush=True)
            return
        _require_fresh_signature(committed.signature_input, committed.signature, self.headers)
        self._send_json({**committed.receipt, "replayed": True})
        job.attempt.receipt_sent = True
        print("event=terminal_replay_receipt_sent", flush=True)

    def _fail(self, job, raw, document):
        """Require the independently authored rejection or projection-fault reason."""
        if self.server.scenario not in {_Scenario.NOMINAL, _Scenario.PROJECTION_RECOVERY}:
            raise ValueError("prediction_scenario_requires_completion")
        recovery = self.server.scenario is _Scenario.PROJECTION_RECOVERY
        expected = AnalysisFailed(
            "runner_execution_failed" if recovery else "input_rejected",
            _PROJECTION_FAILURE_DIAGNOSTIC if recovery else _MODEL_REJECTION_DIAGNOSTIC,
        )
        prepared = prepare_attempt_fail(execution_attempt_ref=job.attempt_ref,
                                        failure_code=document.get("failure_code"), failure_message=document.get("failure_message"))
        if (job is not self.server.jobs[0 if recovery else 1] or prepared.canonical_body != raw
                or prepared.failure_code != expected.failure_code
                or prepared.failure_message != expected.failure_message
                or _PRIVATE_MARKER.encode() in raw):
            raise ValueError("fixed_failure_delivery")
        job.attempt.state = "failed"
        self._send_json({
            "schema_id": ATTEMPT_FAIL_RESPONSE_SCHEMA_ID, "execution_attempt_ref": job.attempt_ref,
            "failure_code": prepared.failure_code, "failure_message": prepared.failure_message,
            "committed_at": _COMMITTED_AT, "replayed": False,
        })

    def do_PUT(self):
        """Require ordered Preparing/Running snapshots on the matching live Attempt."""
        try:
            self._signature(body=True)
            raw, document = self._body()
            path = unquote(urlsplit(self.path).path)
            with self.server.lock:
                job = self._job(path.split("/")[-2], attempt=True)
                if path != f"/provider/v1/execution-attempts/{job.attempt_ref}/progress" or job.attempt is None:
                    raise ValueError("progress_target")
                if (self.server.scenario is _Scenario.START_REPLAY and job is self.server.jobs[0]
                        and self.server.start_replay.phase is not _StartReplayPhase.RECEIPT_SENT):
                    raise ValueError("progress_before_start_replay_receipt")
                phase = AttemptProgressPhase(document.get("phase"))
                prepared = prepare_attempt_progress(execution_attempt_ref=job.attempt_ref,
                                                    phase=phase, condition_code=document.get("condition_code"))
                if (self.server.scenario is _Scenario.TERMINAL_REPLAY and job is self.server.jobs[0]
                        and self.server.committed_completion is not None and not job.attempt.receipt_sent
                        and prepared.canonical_body == raw and phase is AttemptProgressPhase.RUNNING
                        and prepared.condition_code == terminal_report_condition("retrying")):
                    # The API commit already closed this Attempt. Retry status
                    # is best-effort and cannot change the retained obligation.
                    self._send_status(409)
                    return
                snapshots = (*job.attempt.progress, (phase, prepared.condition_code))
                if (job.attempt.state != "in_progress" or prepared.canonical_body != raw
                        or len(snapshots) > 2 or snapshots != _EXPECTED_PROGRESS[:len(snapshots)]):
                    raise ValueError("progress_sequence")
                job.attempt.progress = list(snapshots)
                self._send_json({
                    "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID, "execution_attempt_ref": job.attempt_ref,
                    "phase": phase.value, "condition_code": prepared.condition_code,
                    "updated_at": _STARTED_AT,
                })
        except Exception:
            self._reject("invalid_progress")


def _check_journal(directory: Path, *, confirmed: bool, fingerprint: str) -> int:
    """Observe persisted replay evidence without modifying the outbox.

    TerminalOutbox validates ownership, schema, commands and receipts. Its public
    records() omits confirmed rows; the final witness uses local read-only SQL
    under the same exclusive lock to expose those already-validated receipts.
    This proof-only query is not an operator reader or a new recovery policy.
    """

    phase = "confirmed" if confirmed else "pending"
    store = None
    failed = False
    try:
        store = TerminalOutbox(directory, read_only=True,
                               binding=f"https://fixture:8443|{_PROVIDER_REF}")
        records = store.records()
        if not confirmed:
            if len(records) != 1:
                raise ValueError("pending_record_count")
            key, command, state = records[0]
            facts = store.inspection_facts(key)
            value = parse_canonical_json_bytes(command.canonical_result)
            if (state != "pending" or facts["operation"] != "complete"
                    or facts["job_ref"] != _REPLAY_JOB or command.execution_attempt_ref != _REPLAY_ATTEMPT
                    or facts["command_fingerprint"] != fingerprint
                    or facts["command_byte_count"] != len(command.canonical_body)
                    or value["provider_attempt_key"] != key
                    or facts["send_certainty"] != "may_have_committed"
                    or facts["on_restart"]["automatic_resends"] != "exact_command"):
                raise ValueError("pending_record_facts")
        else:
            if records:
                raise ValueError("unconfirmed_obligation")
            rows = store._db.execute("SELECT key,kind,body,state,receipt,job_ref FROM terminal").fetchall()
            if len(rows) != 2 or {row[5] for row in rows} != {_REPLAY_JOB, _NEXT_JOB}:
                raise ValueError("confirmed_record_count")
            for key, kind, body, state, receipt, job_ref in rows:
                command = restore_attempt_complete(body)
                parsed = parse_attempt_complete_response(receipt, command=command)
                first = job_ref == _REPLAY_JOB
                value = parse_canonical_json_bytes(command.canonical_result)
                if (kind != "complete" or state != "confirmed"
                        or command.execution_attempt_ref != (_REPLAY_ATTEMPT if first else _NEXT_ATTEMPT)
                        or value["provider_attempt_key"] != key or parsed.replayed is not first
                        or (first and "sha256:" + sha256(body).hexdigest() != fingerprint)):
                    raise ValueError("confirmed_record_facts")
    except Exception:
        # Bodies, model results, signatures and private storage errors are not
        # diagnostic text. This reader has no write or API authority.
        print(f"Cannot verify G01 {phase} journal: retained ownership, command or receipt facts did not match the campaign. No journal changes were made.", flush=True)
        failed = True
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                print(f"Cannot finish G01 {phase} journal verification: read-only storage cleanup failed. No journal changes were made.", flush=True)
                failed = True
    if failed:
        return 1
    print(f"G01 {phase} terminal journal verified", flush=True)
    return 0


class _OpenAIHandler(_Handler):
    """Return authored extraction only for the known source and fixture route."""

    def do_POST(self):
        try:
            if (urlsplit(self.path).path != "/v1/chat/completions"
                    or self.headers.get("Authorization") != "Bearer fixture-g01"):
                raise ValueError("interpreter_selection")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2 * 1024 * 1024:
                raise ValueError("interpreter_body_length")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("interpreter_incomplete_body")
            document = json.loads(raw)
            if document.get("model") != "scripted-g01":
                raise ValueError("interpreter_selection")
            source = document["messages"][2]["content"]
            matches = [job for job in self.server.server_a.jobs
                       if job.raw_input.decode("utf-8") == source]
            if not matches:
                raise ValueError("interpreter_source")
            self._send_json({"choices": [{"message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": "g01-local-proof-call", "type": "function", "function": {
                        "name": "submit_interpretation",
                        "arguments": json.dumps({"value": matches[0].job_input, "verbosity": "max"}),
                    },
                }],
            }}]})
        except Exception:
            self.server.server_a.fail("invalid_interpreter_post")
            self._send_status(500)


class _OpenAIServer(ThreadingHTTPServer):
    """Keep interpreter assertions under the private API campaign owner."""

    daemon_threads = True

    def __init__(self, address, server_a):
        super().__init__(address, _OpenAIHandler)
        self.server_a = server_a

    def handle_error(self, request, client_address):
        """Do not disclose private handler state through socketserver tracebacks."""
        self.server_a.fail("interpreter_handler_failed")


def _serve(directory: Path, *, scenario=_Scenario.NOMINAL) -> int:
    """Keep the peer available through post-receipt feed quiescence."""

    if scenario is _Scenario.PROJECTION_RECOVERY:
        holds = ("replacement.hold",)
    elif scenario is _Scenario.TERMINAL_REPLAY:
        holds = ("terminal-replay.hold", "next-job.hold")
    elif scenario is _Scenario.START_REPLAY:
        holds = ("start-replay.hold", "next-job.hold")
    elif scenario is _Scenario.NAMED_REPLACEMENT:
        holds = ("next-job.hold",)
    else:
        holds = ()
    if any(not (directory / name).is_file() or (directory / name).is_symlink() for name in holds):
        print("Cannot begin G01 provider proof: a required host-owned hold is missing or is not a regular file.", flush=True)
        return 1
    with _Server(("0.0.0.0", 8443), scenario=scenario, directory=directory) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(directory / "server.crt", directory / "server.key")
        server.socket = context.wrap_socket(server.socket, server_side=True)
        with _OpenAIServer(("0.0.0.0", 8080), server) as interpreter:
            worker = threading.Thread(target=interpreter.serve_forever, daemon=True)
            worker.start()
            try:
                server.serve_forever()
            finally:
                interpreter.shutdown()
                worker.join()
    if server.failure is not None:
        print(f"Cannot complete G01 provider proof: private peer rejected an exchange ({server.failure}).", flush=True)
        return 1
    if not server.completed:
        print("Cannot complete G01 provider proof: peer stopped before both terminal receipts and a later empty Job feed.", flush=True)
        return 1
    if scenario is _Scenario.NAMED_REPLACEMENT and not server.named_first_job_quiescent:
        print("Cannot complete G01 named-replacement peer proof: both terminal receipts were sent and the final empty feed was observed, but no empty feed was observed after the first receipt while the second Job was held.", flush=True)
        return 1
    if scenario is _Scenario.PROJECTION_RECOVERY:
        print("G01 provider output-failure receipt, replacement prediction and feed quiescence OK", flush=True)
    elif scenario is _Scenario.TERMINAL_REPLAY:
        print("G01 exact terminal replay, new prediction and feed quiescence OK", flush=True)
    elif scenario is _Scenario.START_REPLAY:
        print("G01 exact start replay, two predictions and feed quiescence OK", flush=True)
    elif scenario is _Scenario.NAMED_REPLACEMENT:
        print("G01 named replacement peer: two prediction receipts and feed quiescence OK", flush=True)
    else:
        print("G01 provider hello, checkpoint prediction, private loaded rejection and feed quiescence OK", flush=True)
    return 0


def _healthcheck() -> int:
    """Probe only listener readiness; provider HTTPS exchanges establish trust."""

    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with socket.create_connection(("127.0.0.1", 8443), timeout=2) as connection:
            with context.wrap_socket(connection, server_hostname="fixture"):
                pass
        with socket.create_connection(("127.0.0.1", 8080), timeout=2):
            return 0
    except OSError:
        return 1


def main() -> int:
    """Expose the existing proof lifecycle's init, serve and healthcheck actions."""

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "serve", "serve-recovery", "serve-terminal-replay", "serve-start-replay", "serve-named-replacement",
                                          "journal-pending", "journal-confirmed", "healthcheck"))
    parser.add_argument("directory", nargs="?", type=Path)
    parser.add_argument("--command-fingerprint")
    arguments = parser.parse_args()
    if arguments.action == "healthcheck":
        return _healthcheck()
    if arguments.directory is None:
        parser.error("directory is required for initialization, serving and journal checks")
    if arguments.action == "init":
        _initialize(arguments.directory)
        return 0
    if arguments.action in {"journal-pending", "journal-confirmed"}:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", arguments.command_fingerprint or ""):
            parser.error("journal checks require --command-fingerprint=sha256:<64 lowercase hex digits>")
        return _check_journal(arguments.directory, confirmed=arguments.action == "journal-confirmed",
                              fingerprint=arguments.command_fingerprint)
    scenario = {"serve": _Scenario.NOMINAL, "serve-recovery": _Scenario.PROJECTION_RECOVERY,
                "serve-terminal-replay": _Scenario.TERMINAL_REPLAY,
                "serve-start-replay": _Scenario.START_REPLAY,
                "serve-named-replacement": _Scenario.NAMED_REPLACEMENT}[arguments.action]
    return _serve(arguments.directory, scenario=scenario)


if __name__ == "__main__":
    raise SystemExit(main())
