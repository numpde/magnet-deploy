"""Assert G01 provider delivery against private HTTPS peers and real inference.

Copy the default product's ephemeral trust and canonical API-exchange seams,
without its interpreter. This peer supplies two authored Jobs and accepts only
the corresponding prediction and fixed loaded-model rejection, or an opt-in
output fault followed by a prediction from a replacement runner. It checks the
signed request header class, not cryptographic signature verification, numerical
accuracy, provider journal persistence or changed-artifact replacement. Captured inputs,
results and generated keys stay out of fixture logs and committed artifacts.
"""

from __future__ import annotations

import argparse
from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
from pathlib import Path
import socket
import ssl
import threading
from urllib.parse import parse_qsl, unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID

from magnet_provider.analysis_contract import ClassifiedAnalysisFailure
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID, ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    prepare_attempt_complete, prepare_attempt_fail,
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
from magnet_provider_bindings.g_01_nmr_forward.binding import IMPLEMENTATION
from magnet_provider_bindings.g_01_nmr_forward.identity import ANALYSIS_KIND_REF
from magnet_provider_bindings.g_01_nmr_forward.processor import RESULT_SCHEMA_ID


_PROVIDER_REF = "provider:g01-local-proof"
_CREDENTIAL_REF = "credential:run-g01-local-proof-ed25519"
_PRIVATE_MARKER = "private-g01-rejection-marker"
_STARTED_AT = "2026-07-17T01:00:03Z"
_COMMITTED_AT = "2026-07-17T01:00:04Z"
_DISPLAY_NAME = "Local G01 proof"
_DESCRIPTION = "Private checkpoint-backed G01 fixture"
_EXPECTED_PROGRESS = ((AttemptProgressPhase.PREPARING, None), (AttemptProgressPhase.RUNNING, None))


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
        'schema_id = "magnet.provider.binding.g01.config.v1"\n\n[runner]\n'
        'startup_timeout_seconds = 45\nrequest_timeout_seconds = 180\n'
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
                  x509.DNSName("fixture"), x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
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
    model_input: dict
    attempt: _Attempt | None = None

    @property
    def raw_input(self) -> bytes:
        return canonical_json_bytes(self.model_input)

    @property
    def fingerprint(self) -> str:
        return "sha256:" + sha256(self.raw_input).hexdigest()


class _Server(ThreadingHTTPServer):
    """Serialize peer state while allowing independent provider HTTP channels."""

    daemon_threads = True

    def __init__(self, address, *, replacement_hold: Path | None = None):
        super().__init__(address, _Handler)
        self.lock = threading.RLock()
        self.jobs = (
            _Job("job:g01-prediction", "execution_attempt:sha256:" + "1" * 64,
                 "2026-07-17T01:00:02Z", {"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "DMSO-d6"}),
            _Job("job:g01-rejection", "execution_attempt:sha256:" + "2" * 64,
                 "2026-07-17T01:00:01Z", {"smiles": _PRIVATE_MARKER, "h_solvent": "CDCl3", "c_solvent": "DMSO-d6"}),
        )
        self.replacement_hold = replacement_hold
        if replacement_hold is not None:
            self.jobs = (
                _Job("job:g01-output-fault", "execution_attempt:sha256:" + "3" * 64,
                     "2026-07-17T01:00:02Z", {"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "DMSO-d6"}),
                _Job("job:g01-replacement-prediction", "execution_attempt:sha256:" + "4" * 64,
                     "2026-07-17T01:00:01Z", {"smiles": "CO", "h_solvent": "CDCl3", "c_solvent": "DMSO-d6"}),
            )
        self.hello_observed = False
        self.feed_views: list[bool] = []
        self.failure: str | None = None
        self.completed = False

    def visible(self, job: _Job) -> bool:
        """Keep the replacement Job pending until receipt sending and host release.

        The host removes the precreated hold only after verifying a distinct
        running runner container. Receipt sending is not journal persistence.
        """

        if self.replacement_hold is None or job is self.jobs[0]:
            return True
        first = self.jobs[0].attempt
        return (first is not None and first.state == "failed" and first.receipt_sent
                and not self.replacement_hold.exists())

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
                if job.attempt is None or job.attempt.state != "in_progress":
                    raise ValueError("terminal_attempt_state")
                if tuple(job.attempt.progress) != _EXPECTED_PROGRESS:
                    raise ValueError("terminal_progress")
                if path == "/provider/v1/execution-attempts/complete":
                    self._complete(job, raw, document)
                elif path == "/provider/v1/execution-attempts/fail":
                    self._fail(job, raw, document)
                else:
                    raise ValueError("post_target")
                # Successful write means the receipt was sent, not that the
                # provider has persisted it. A later signed empty feed is still required.
                job.attempt.receipt_sent = True
                if self.server.replacement_hold is not None and job is self.server.jobs[0]:
                    print("event=failure_receipt_sent", flush=True)
        except Exception:
            self._reject("invalid_post")

    def _start(self, raw, document):
        """Admit one fresh correlated Attempt for each authored Job."""
        job = self._job(document.get("job_ref"))
        prepared = prepare_attempt_start(job_ref=job.job_ref, provider_ref=_PROVIDER_REF,
                                         provider_attempt_key=document.get("provider_attempt_key"))
        if prepared.canonical_body != raw or job.attempt is not None or not self.server.visible(job):
            raise ValueError("nonfresh_start")
        job.attempt = _Attempt(prepared.provider_attempt_key)
        self._send_json({
            "schema_id": ATTEMPT_START_RESPONSE_SCHEMA_ID, "analysis_kind_ref": ANALYSIS_KIND_REF,
            "execution_attempt_ref": job.attempt_ref, "job_ref": job.job_ref,
            "provider_ref": _PROVIDER_REF, "replayed": False, "started_at": _STARTED_AT, "state": "in_progress",
        })

    def _complete(self, job, raw, document):
        """Commit the scenario's prediction with correlated input and both heads."""
        result = b64decode(document.get("canonical_result_base64"), validate=True)
        prepared = prepare_attempt_complete(execution_attempt_ref=job.attempt_ref,
                                           result_schema_id=document.get("result_schema_id"), canonical_result=result)
        value = parse_canonical_json_bytes(result)
        prediction_job = self.server.jobs[0 if self.server.replacement_hold is None else 1]
        if (job is not prediction_job or prepared.canonical_body != raw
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
        self._send_json({
            "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID, "analysis_result_ref": result_ref,
            "execution_attempt_ref": job.attempt_ref, "result_byte_length": len(result),
            "result_fingerprint": fingerprint, "result_schema_id": RESULT_SCHEMA_ID,
            "committed_at": _COMMITTED_AT, "replayed": False,
        })

    def _fail(self, job, raw, document):
        """Commit only the scenario's fixed failure policy, never runner text."""
        policy = IMPLEMENTATION.parse_failure_policy(IMPLEMENTATION.failure_policy_path.read_bytes())
        recovery = self.server.replacement_hold is not None
        expected = policy.resolve(ClassifiedAnalysisFailure("runner_execution_failed" if recovery else "model_input_rejected"))
        prepared = prepare_attempt_fail(execution_attempt_ref=job.attempt_ref,
                                        failure_code=document.get("failure_code"), failure_message=document.get("failure_message"))
        if (job is not self.server.jobs[0 if recovery else 1] or prepared.canonical_body != raw
                or prepared.failure_code != expected.failure_code
                or prepared.failure_message != expected.failure_message or _PRIVATE_MARKER.encode() in raw):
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
                phase = AttemptProgressPhase(document.get("phase"))
                prepared = prepare_attempt_progress(execution_attempt_ref=job.attempt_ref,
                                                    phase=phase, condition_code=document.get("condition_code"))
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


def _serve(directory: Path, *, recovery: bool = False) -> int:
    """Keep the peer available through post-receipt feed quiescence."""

    hold = directory / "replacement.hold" if recovery else None
    if hold is not None and (not hold.is_file() or hold.is_symlink()):
        print("Cannot begin G01 recovery proof: the host-owned replacement hold is missing or is not a regular file.", flush=True)
        return 1
    server = _Server(("0.0.0.0", 8443), replacement_hold=hold)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "server.crt", directory / "server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    if server.failure is not None:
        print(f"Cannot complete G01 provider proof: private peer rejected an exchange ({server.failure}).", flush=True)
        return 1
    if not server.completed:
        print("Cannot complete G01 provider proof: peer stopped before both terminal receipts and a later empty Job feed.", flush=True)
        return 1
    if recovery:
        print("G01 provider output-failure receipt, replacement prediction and feed quiescence OK", flush=True)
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
                return 0
    except OSError:
        return 1


def main() -> int:
    """Expose the existing proof lifecycle's init, serve and healthcheck actions."""

    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "serve", "serve-recovery", "healthcheck"))
    parser.add_argument("directory", nargs="?", type=Path)
    arguments = parser.parse_args()
    if arguments.action == "healthcheck":
        return _healthcheck()
    if arguments.directory is None:
        parser.error("directory is required for init, serve and serve-recovery")
    if arguments.action == "init":
        _initialize(arguments.directory)
        return 0
    return _serve(arguments.directory, recovery=arguments.action == "serve-recovery")


if __name__ == "__main__":
    raise SystemExit(main())
