"""Prove one private provider hello and one loaded-runner Job per capability.

Copy default's ephemeral trust/interpreter seams and G01's receipt-state checks.
This nominal peer checks signed header presence, canonical commands and result
provenance, not cryptographic signature validity or numerical/scientific quality.
Authored inputs, captured results and generated keys remain private.
"""

from __future__ import annotations

import argparse
from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import socket
import ssl
import threading
from urllib.parse import parse_qsl, unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from cryptography.x509.oid import NameOID

from magnet_provider.analysis_implementation import AnalysisImplementation
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    prepare_attempt_complete,
)
from magnet_provider.attempt_progress import (
    ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
    AttemptProgressPhase,
    prepare_attempt_progress,
)
from magnet_provider.attempt_read import ATTEMPT_READ_RESPONSE_SCHEMA_ID
from magnet_provider.attempt_start import (
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    prepare_attempt_start,
)
from magnet_provider.canonical_json import (
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.execution_attempt_inventory import (
    EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID,
    MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
    render_execution_attempt_inventory_query,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import E01InterpretationCapability
from magnet_provider_bindings.e_02_ch_nmrexp.processor import InterpretationCapability as E02InterpretationCapability
from magnet_runner_contracts.runner_e_01_jvae_nmrexp.session import encode_model_input as encode_e01
from magnet_runner_contracts.runner_e_02_ch_nmrexp.session import encode_model_input as encode_e02
from magnet_runner_contracts.runner_g_01_nmr_forward import session as g01_session
from magnet_provider.job_feed import JOBS_LIST_RESPONSE_SCHEMA_ID
from magnet_provider.job_input import (
    JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
    JOB_INPUT_SCHEMA_ID,
)
from magnet_provider.provider_hello import (
    PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
    ProviderHelloAnalysisOffering,
    prepare_provider_hello,
)
from magnet_provider_products.proart import PRODUCT


_PROVIDER_REF = "provider:fw-a"
_HELLO_DISPLAY_NAME = "Fixture provider"
_HELLO_SERVICE_DESCRIPTION = "Fixture service"
_INTERPRETER_CONFIGURATIONS = {
    "e01": {
        "configuration_id": "provider-e2e-e01",
        "api_key": "fixture-e01",
        "model": "scripted-e01",
    },
    "e02": {
        "configuration_id": "provider-e2e-e02",
        "api_key": "fixture-e02",
        "model": "scripted-e02",
    },
    "g01": {
        "configuration_id": "provider-e2e-g01",
        "api_key": "fixture-g01",
        "model": "scripted-g01",
    },
}
_SOURCE_PATH = Path(
    "/reviewed-root/products/default/provider/proof/fixtures/"
    "mestrec_peak_table.txt"
)
_SEMANTIC_INPUT_PATH = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/runner/serve-check-input.json"
)


def _initialize(output: Path) -> None:
    """Create only run-local signing, trust, and three binding configurations."""
    output.mkdir(mode=0o755, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("Cannot initialize ProArt proof material: the output directory must be empty.")
    provider = output / "provider"
    peer = output / "peer"
    provider.mkdir(mode=0o700)
    peer.mkdir(mode=0o700)
    signing_key = ed25519.Ed25519PrivateKey.generate()
    _write(
        provider / "provider.signing.private.json",
        canonical_json_bytes(
            {
                "algorithm": "ed25519",
                "credential_ref": "credential:run-fw-a-ed25519",
                "principal_ref": _PROVIDER_REF,
                "private_key_pkcs8_pem": signing_key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode("ascii"),
                "profile": "run",
                "public_key_spki_der_b64": b64encode(
                    signing_key.public_key().public_bytes(
                        serialization.Encoding.DER,
                        serialization.PublicFormat.SubjectPublicKeyInfo,
                    )
                ).decode("ascii"),
                "schema_id": "nmr.provider.private_signing_credential.v1",
            }
        )
        + b"\n",
        mode=0o600,
    )
    secrets = provider / "secrets"
    secrets.mkdir(mode=0o700)
    for implementation in PRODUCT.implementations:
        implementation_ref = implementation.identity.implementation_ref
        configuration = _INTERPRETER_CONFIGURATIONS[implementation_ref]
        _write_interpreter_config(
            secrets / implementation_ref,
            configuration_id=configuration["configuration_id"],
            api_key=configuration["api_key"],
            model=configuration["model"],
        )
    _write_provider_config(provider)
    implementations = provider / "implementations"
    implementations.mkdir(mode=0o700)
    _write_e01_binding_config(implementations)
    _write_e02_binding_config(implementations)
    _write(implementations / "g01.toml", (
        'schema_id = "magnet.provider.binding.g01.config.v2"\n\n[runner]\n'
        "startup_timeout_seconds = 45\nrequest_timeout_seconds = 180\n"
        '\n[interpreter]\nrequest_timeout_seconds = 90\nturn_timeout_seconds = 190\n'
        'interpretation_timeout_seconds = 900\n'
        'endpoint_config_directory = "/run/secrets/magnet-provider/implementations/g01/openai-chat-completions.d"\n'
    ).encode("ascii"), mode=0o600)
    _write_tls_material(peer=peer, provider=provider)


def _write_interpreter_config(
    secret_root: Path,
    *,
    configuration_id: str,
    api_key: str,
    model: str,
) -> None:
    """Install one authored endpoint under its own private binding directory."""
    secret_root.mkdir(mode=0o700)
    interpreter = secret_root / "openai-chat-completions.d"
    interpreter.mkdir(mode=0o700)
    _write(
        interpreter / "10-fixture.toml",
        (
            f'id = "{configuration_id}"\n'
            'base_url = "http://fixture:8080/v1"\n'
            f'api_key = "{api_key}"\n'
            f'model = "{model}"\n'
        ).encode("utf-8"),
        mode=0o600,
    )


def _write_provider_config(provider: Path) -> None:
    """Write one private identity and all three bounded lane policies."""
    hello = (
        f'[hello]\ndisplay_name = "{_HELLO_DISPLAY_NAME}"\n'
        f'description = "{_HELLO_SERVICE_DESCRIPTION}"\n'
        "publication_interval_seconds = 60\n\n"
        "[attempt_reconciliation]\n"
        "poll_interval_seconds = 12\n\n"
    ).encode("utf-8")
    implementation_policies = "".join(
        _implementation_policy(implementation)
        for implementation in PRODUCT.implementations
    ).encode("utf-8")
    _write(
        provider / "provider.toml",
        b'schema_id = "magnet.provider.process.config.v1-5"\n'
        b'product_id = "proart"\n\n'
        b"[signing_identity]\n"
        b'profile = "run"\n'
        b'provider_ref = "provider:fw-a"\n'
        b'credential_ref = "credential:run-fw-a-ed25519"\n\n'
        b"[server_a]\n"
        b'origin = "https://fixture:8443"\n'
        b"http_io_timeout_seconds = 30\n"
        b'tls_ca_certificate_path = '
        b'"/run/config/magnet-provider/server-a-ca.crt"\n\n'
        b"[shutdown]\n"
        b"drain_timeout_seconds = 330\n\n"
        + hello
        + implementation_policies,
        mode=0o600,
    )


def _implementation_policy(implementation: AnalysisImplementation) -> str:
    """Keep all authored Jobs in the same bounded, private generation window."""
    implementation_ref = implementation.identity.implementation_ref
    configuration_id = "proart-proof-" + implementation_ref
    return (
        f"[implementations.{implementation_ref}]\n"
        "operational_poll_interval_seconds = 1\n\n"
        f"[implementations.{implementation_ref}.run_generation]\n"
        f'id = "{configuration_id}"\n'
        "not_before = 2026-07-17T00:00:00Z\n"
        "not_after = 2026-07-18T00:00:00Z\n\n"
        f"[implementations.{implementation_ref}.feed]\n"
        "page_size = 10\n"
        "maximum_pages = 2\n\n"
        f"[implementations.{implementation_ref}.attempt_observation]\n"
        "maximum_gap_seconds = 45\n\n"
        f"[implementations.{implementation_ref}.analysis_unavailable]\n"
        "initial_retry_interval_seconds = 1\n"
        "maximum_retry_interval_seconds = 4\n\n"
    )


def _write_e01_binding_config(implementations: Path) -> None:
    """Use the default proof's E01 runner and interpreter timeout budgets."""
    _write(
        implementations / "e01.toml",
        b'schema_id = "magnet.provider.binding.e01.config.v1"\n\n'
        b"[runner]\n"
        b"startup_timeout_seconds = 45\n"
        b"request_timeout_seconds = 300\n\n"
        b"[interpreter]\n"
        b"request_timeout_seconds = 10\n"
        b"turn_timeout_seconds = 30\n"
        b"interpretation_timeout_seconds = 90\n",
        mode=0o600,
    )


def _write_e02_binding_config(implementations: Path) -> None:
    """Use the default proof's E02 runner and interpreter timeout budgets."""
    _write(
        implementations / "e02.toml",
        b'schema_id = "magnet.provider.binding.e02.config.v1"\n\n'
        b"[runner]\n"
        b"startup_timeout_seconds = 45\n"
        b"request_timeout_seconds = 300\n\n"
        b"[interpreter]\n"
        b"request_timeout_seconds = 10\n"
        b"turn_timeout_seconds = 30\n"
        b"interpretation_timeout_seconds = 90\n",
        mode=0o600,
    )


def _write_tls_material(*, peer: Path, provider: Path) -> None:
    """Create the default proof's one-day private CA and fixture certificate."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "provider-e2e")])
    now = datetime.now(UTC)
    valid_from = now - timedelta(days=1)
    valid_until = now + timedelta(days=1)
    ca = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid_from)
        .not_valid_after(valid_until)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture")])
    server = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(valid_from)
        .not_valid_after(valid_until)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("fixture"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write(peer / "server.crt", server.public_bytes(serialization.Encoding.PEM))
    _write(
        peer / "server.key",
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        mode=0o600,
    )
    _write(
        provider / "server-a-ca.crt",
        ca.public_bytes(serialization.Encoding.PEM),
    )


def _write(path: Path, content: bytes, *, mode: int = 0o644) -> None:
    """Write generated material with the caller's deliberate fixture mode."""
    path.write_bytes(content)
    path.chmod(mode)



@dataclass
class _Job:
    """Own one authored input and its independent committed/receipt evidence."""

    implementation: AnalysisImplementation
    job_ref: str
    attempt_ref: str
    input: bytes
    semantic_input: dict
    wire_input: dict
    provider_attempt_key: str | None = None
    progress: list = field(default_factory=list)
    succeeded: bool = False
    receipt_sent: bool = False
    drained: bool = False
    feed_views: list = field(default_factory=list)

    @property
    def input_fingerprint(self) -> str:
        return "sha256:" + sha256(self.input).hexdigest()


def _jobs() -> tuple[_Job, ...]:
    """Construct reviewed inputs through the actual inverse-model capabilities."""

    e01 = json.loads(_SEMANTIC_INPUT_PATH.read_bytes())
    # The E02 runner-only fixture is carbon-only. This provider capability
    # requires both nuclei; retain the reviewed test_e02_analysis_binding shape.
    e02 = {
        "atom_inventory": [
            {"atomic_number": 6, "isotope": 0, "formal_charge": 0, "count": 2},
            {"atomic_number": 8, "isotope": 0, "formal_charge": 0, "count": 1},
        ],
        "nmr": {
            nucleus: {"mhz": mhz, "solvent": "CDCl3", "peaks": [{
                "shift_lo": shift, "shift_hi": shift, "integral": integral,
                "j_vals": [], "multiplicity": "s",
            }]}
            for nucleus, mhz, shift, integral in (
                ("1H", 400.0, 1.2, 3.0), ("13C", 100.0, 50.0, 1.0)
            )
        },
    }
    g01 = {"smiles": "CCO", "solvent": "CDCl3"}
    g01_wire = {"smiles": "CCO", "h_solvent": "CDCl3", "c_solvent": "CDCl3"}
    source = _SOURCE_PATH.read_bytes()
    values = (
        (source, e01, encode_e01(E01InterpretationCapability().construct_interpretation(e01))),
        (b"C2H6O; 1H (400 MHz, CDCl3): 1.2 ppm (s, 3H); 13C (100 MHz, CDCl3): 50 ppm.\n",
         e02, encode_e02(E02InterpretationCapability().construct_interpretation(e02))),
        (b"SMILES: CCO\nSolvent: CDCl3\n", g01, g01_wire),
    )
    return tuple(
        _Job(implementation, "job:proart-" + implementation.identity.implementation_ref,
             "execution_attempt:sha256:" + str(index + 2) * 64, *values[index])
        for index, implementation in enumerate(PRODUCT.implementations)
    )


class _Server(ThreadingHTTPServer):
    """Serialize three independent lane exchanges and finish only after drain."""

    daemon_threads = True

    def __init__(self, address):
        super().__init__(address, _Handler)
        self.jobs = _jobs()
        self.lock = threading.RLock()
        self.failure = None
        self.hello_observed = False
        self.completed = False

    def fail(self, reason):
        """Keep only a fixed classification, never request or exception text."""
        with self.lock:
            if self.failure is not None:
                return
            self.failure = reason
        threading.Thread(target=self.shutdown, daemon=True).start()

    def finish_if_drained(self):
        """A sent terminal receipt alone does not finish the nominal proof."""
        if (self.failure is None and not self.completed and self.hello_observed
                and all(job.receipt_sent and job.drained for job in self.jobs)):
            self.completed = True
            threading.Thread(target=self.shutdown, daemon=True).start()

    def handle_error(self, request, client_address):
        """Suppress socketserver's default traceback of private handler state."""
        self.fail("peer_handler_failed")


class _BaseHandler(BaseHTTPRequestHandler):
    """Keep private HTTP bodies and response writes off the logging surface."""

    protocol_version = "HTTP/1.1"

    def log_message(self, _format, *arguments):
        """Do not publish caller-controlled HTTP targets."""
        return

    def _body(self):
        """Read one bounded request body or reject a truncated exchange."""
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 2 * 1024 * 1024:
            raise ValueError("body_length")
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("body_truncated")
        return raw

    def _send(self, value, *, status=200):
        """Write a canonical response; write failure must precede receipt evidence."""
        raw = canonical_json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

class _Handler(_BaseHandler):
    """Accept only this fresh three-Job campaign's canonical signed exchanges."""

    def _signature(self, body=False):
        """Require the signed-header class, not cryptographic verification."""
        # Cryptographic verification belongs to upstream verifier contract tests.
        required = {"Host", "Signature", "Signature-Input"}
        if body:
            required |= {"Content-Digest", "Content-Type"}
        if any(not self.headers.get(name) for name in required):
            raise ValueError("unsigned_request")

    def _job(self, *, job_ref=None, attempt_ref=None):
        """Resolve exactly one authored Job from a native route or body reference."""
        matches = [job for job in self.server.jobs if (
            job.job_ref == job_ref if job_ref is not None else job.attempt_ref == attempt_ref
        )]
        if len(matches) != 1:
            raise ValueError("job_correlation")
        return matches[0]

    def do_GET(self):
        """Serve signed inventory, per-lane feeds, input and committed Attempt state."""
        try:
            self._signature()
            target = urlsplit(self.path)
            path = unquote(target.path)
            with self.server.lock:
                if path == "/provider/v1/jobs":
                    self._send(self._feed(target.query))
                    self.server.finish_if_drained()
                elif path == "/provider/v1/execution-attempts":
                    if target.query != render_execution_attempt_inventory_query(
                        limit=MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS
                    ).decode("ascii"):
                        raise ValueError("inventory_query")
                    self._send({"attempts": [], "next_cursor": None,
                                "schema_id": EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID})
                elif path.startswith("/provider/v1/jobs/") and path.endswith("/input"):
                    job = self._job(job_ref=path[len("/provider/v1/jobs/"):-len("/input")])
                    self._send({"canonical_input_base64": b64encode(job.input).decode("ascii"),
                                "input_byte_length": len(job.input), "input_fingerprint": job.input_fingerprint,
                                "input_schema_id": JOB_INPUT_SCHEMA_ID, "job_ref": job.job_ref,
                                "schema_id": JOB_INPUT_READ_RESPONSE_SCHEMA_ID})
                elif path.startswith("/provider/v1/execution-attempts/"):
                    job = self._job(attempt_ref=path[len("/provider/v1/execution-attempts/"):])
                    if job.provider_attempt_key is None:
                        raise ValueError("attempt_not_started")
                    self._send({"execution_attempt_ref": job.attempt_ref, "job_ref": job.job_ref,
                                "job_state": "closed" if job.succeeded else "open",
                                "state": "succeeded" if job.succeeded else "in_progress",
                                "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID})
                else:
                    raise ValueError("get_target")
        except Exception:
            self.server.fail("invalid_server_a_get")
            self._send({"error": "fixture rejected request"}, status=500)

    def _feed(self, query):
        """Advance one lane's feed evidence while the caller holds the peer lock."""
        fields = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
        if len(fields) != 3 or len(dict(fields)) != 3:
            raise ValueError("feed_query")
        fields = dict(fields)
        matches = [job for job in self.server.jobs
                   if job.implementation.identity.analysis_kind_ref == fields.get("analysis_kind_ref")]
        if (len(matches) != 1 or fields.get("limit") != "10"
                or fields.get("has_provider_execution_attempt") not in {"true", "false"}):
            raise ValueError("feed_selection")
        job = matches[0]
        attempted = fields["has_provider_execution_attempt"] == "true"
        if len(job.feed_views) < 2 and attempted != (True, False)[len(job.feed_views)]:
            raise ValueError("initial_feed_order")
        job.feed_views.append(attempted)
        # Native lanes switch permanently to unattempted feeds after startup;
        # requiring another attempted view would prevent a completed proof.
        if job.receipt_sent and not attempted:
            job.drained = True
        visible = not job.succeeded and ((job.provider_attempt_key is not None) == attempted)
        kind = job.implementation.identity.analysis_kind_ref
        return {
            "analysis_kind_ref": kind, "has_provider_execution_attempt": attempted,
            "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID, "next_cursor": None,
            "jobs": [{"analysis_kind_ref": kind, "created_at": "2026-07-17T01:00:00Z",
                      "input_byte_length": len(job.input), "input_fingerprint": job.input_fingerprint,
                      "input_schema_id": JOB_INPUT_SCHEMA_ID, "job_ref": job.job_ref}] if visible else [],
        }

    def do_POST(self):
        """Serialize hello, fresh start and completion without echoing private failures."""
        try:
            self._signature(body=True)
            raw = self._body()
            document = parse_canonical_json_bytes(raw)
            path = urlsplit(self.path).path
            with self.server.lock:
                if path == "/provider/v1/hello":
                    expected = prepare_provider_hello(
                        provider_ref=_PROVIDER_REF, display_name=_HELLO_DISPLAY_NAME,
                        description=_HELLO_SERVICE_DESCRIPTION,
                        analysis_offerings=tuple(ProviderHelloAnalysisOffering(
                            implementation.identity.analysis_kind_ref,
                            implementation.hello_description_path.read_text(encoding="utf-8"),
                        ) for implementation in PRODUCT.implementations),
                    )
                    if raw != expected.canonical_body:
                        raise ValueError("complete_hello")
                    self._send({"accepted_at": "2026-07-17T01:00:00Z", "provider_ref": _PROVIDER_REF,
                                "schema_id": PROVIDER_HELLO_RESPONSE_SCHEMA_ID})
                    self.server.hello_observed = True
                    self.server.finish_if_drained()
                elif path == "/provider/v1/execution-attempts/start":
                    self._start(raw, document)
                elif path == "/provider/v1/execution-attempts/complete":
                    self._complete(raw, document)
                else:
                    raise ValueError("post_target")
        except Exception:
            self.server.fail("invalid_server_a_post")
            self._send({"error": "fixture rejected request"}, status=500)

    def _start(self, raw, document):
        """Commit exactly one fresh Attempt under the caller-held peer lock."""
        job = self._job(job_ref=document.get("job_ref"))
        command = prepare_attempt_start(job_ref=job.job_ref, provider_ref=_PROVIDER_REF,
                                        provider_attempt_key=document.get("provider_attempt_key"))
        if job.provider_attempt_key is not None or raw != command.canonical_body:
            raise ValueError("fresh_start")
        job.provider_attempt_key = command.provider_attempt_key
        self._send({"analysis_kind_ref": job.implementation.identity.analysis_kind_ref,
                    "execution_attempt_ref": job.attempt_ref, "job_ref": job.job_ref,
                    "provider_ref": _PROVIDER_REF, "replayed": False, "state": "in_progress",
                    "started_at": "2026-07-17T01:00:01Z", "schema_id": ATTEMPT_START_RESPONSE_SCHEMA_ID})

    def do_PUT(self):
        """Correlate ordered progress by its URL; the body carries no Attempt ref."""
        try:
            self._signature(body=True)
            raw = self._body()
            document = parse_canonical_json_bytes(raw)
            path = unquote(urlsplit(self.path).path)
            with self.server.lock:
                prefix = "/provider/v1/execution-attempts/"
                if not path.startswith(prefix) or not path.endswith("/progress"):
                    raise ValueError("progress_target")
                job = self._job(attempt_ref=path[len(prefix):-len("/progress")])
                phase = AttemptProgressPhase(document.get("phase"))
                command = prepare_attempt_progress(execution_attempt_ref=job.attempt_ref,
                            phase=phase, condition_code=document.get("condition_code"))
                expected = [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING]
                if (job.provider_attempt_key is None or job.succeeded
                        or len(job.progress) >= len(expected)
                        or phase != expected[len(job.progress)]
                        or command.condition_code is not None or raw != command.canonical_body):
                    raise ValueError("progress_order")
                job.progress.append(phase)
                self._send({"condition_code": None, "execution_attempt_ref": job.attempt_ref,
                            "phase": phase.value, "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
                            "updated_at": "2026-07-17T01:00:01.500000Z"})
        except Exception:
            self.server.fail("invalid_server_a_put")
            self._send({"error": "fixture rejected request"}, status=500)

    def _complete(self, raw, document):
        """Validate and commit under the peer lock, then record a sent receipt.

        Result bytes remain handler-local; failed writes leave success committed
        without claiming receipt delivery or authorizing campaign completion.
        """
        job = self._job(attempt_ref=document.get("execution_attempt_ref"))
        result = b64decode(document.get("canonical_result_base64"), validate=True)
        command = prepare_attempt_complete(execution_attempt_ref=job.attempt_ref,
                    result_schema_id=document.get("result_schema_id"), canonical_result=result)
        value = parse_canonical_json_bytes(result)
        schema = job.implementation.result_schema_id
        if (job.succeeded or job.provider_attempt_key is None or raw != command.canonical_body
                or command.result_schema_id != schema or value.get("schema_id") != schema
                or value.get("provider_attempt_key") != job.provider_attempt_key
                or value.get("model_input") != job.wire_input
                or job.progress != [AttemptProgressPhase.PREPARING, AttemptProgressPhase.RUNNING]):
            raise ValueError("completion_correlation")
        ref = job.implementation.identity.implementation_ref
        if ref == "g01":
            # Reuse the real shape owner. This synthetic envelope validates
            # delivered rows; it does not observe the runner's request ID.
            g01_session.validate_predict_response({
                "schema_id": g01_session.PREDICT_RESPONSE_SCHEMA_ID,
                "request_id": 0, "result": value.get("prediction"),
            }, {
                "schema_id": g01_session.PREDICT_REQUEST_SCHEMA_ID,
                "request_id": 0, "model_input": job.wire_input,
            })
        else:
            config = _INTERPRETER_CONFIGURATIONS[ref]
            if value.get("interpretation") != {
                "attempted_configuration_ids": [config["configuration_id"]],
                "configuration_id": config["configuration_id"], "model": config["model"],
            }:
                raise ValueError("inverse_result_provenance")
            # Both binding runners disable token output. Their processor-owned
            # projections add a sequential index to text (E01) or SMILES (E02).
            candidates = value.get("candidates")
            field = "text" if ref == "e01" else "smiles"
            if type(candidates) is not list or not candidates:
                raise ValueError("inverse_candidates")
            for index, candidate in enumerate(candidates):
                if (type(candidate) is not dict or set(candidate) != {"index", field}
                        or type(candidate["index"]) is not int or candidate["index"] != index
                        or type(candidate[field]) is not str):
                    raise ValueError("inverse_candidate_shape")
        fingerprint = "sha256:" + sha256(result).hexdigest()
        result_ref = "analysis_result:sha256:" + sha256(canonical_json_bytes({
            "execution_attempt_ref": job.attempt_ref, "result_fingerprint": fingerprint,
            "result_schema_id": schema,
        })).hexdigest()
        job.succeeded = True
        self._send({"analysis_result_ref": result_ref, "committed_at": "2026-07-17T01:00:02Z",
                    "execution_attempt_ref": job.attempt_ref, "replayed": False,
                    "result_byte_length": len(result), "result_fingerprint": fingerprint,
                    "result_schema_id": schema, "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID})
        job.receipt_sent = True


class _OpenAIHandler(_BaseHandler):
    """Return authored tool input for each exact fixture source/credential/model."""

    def do_POST(self):
        """Return authored tool input only for an exact fixture credential/model pair."""
        try:
            if urlsplit(self.path).path != "/v1/chat/completions":
                raise ValueError("interpreter_target")
            document = json.loads(self._body())
            matches = [job for job in self.server.server_a.jobs
                       if job.implementation.identity.implementation_ref in _INTERPRETER_CONFIGURATIONS
                       and self.headers.get("Authorization") == "Bearer " + _INTERPRETER_CONFIGURATIONS[
                           job.implementation.identity.implementation_ref]["api_key"]
                       and document.get("model") == _INTERPRETER_CONFIGURATIONS[
                           job.implementation.identity.implementation_ref]["model"]]
            if len(matches) != 1:
                raise ValueError("interpreter_selection")
            if document.get("messages", [])[2].get("content") != matches[0].input.decode("utf-8"):
                raise ValueError("interpreter_source")
            self._send({"choices": [{"message": {
                "content": None, "role": "assistant", "tool_calls": [{
                    "function": {"arguments": json.dumps({"value": matches[0].semantic_input}),
                                 "name": "submit_interpretation"},
                    "id": "proart-fixture-call", "type": "function",
                }],
            }}]})
        except Exception:
            self.server.server_a.fail("invalid_interpreter_post")
            self._send({"error": "fixture rejected request"}, status=500)


class _OpenAIServer(ThreadingHTTPServer):
    """Keep interpreter failure in the same private nominal campaign owner."""
    daemon_threads = True

    def __init__(self, address, server_a):
        super().__init__(address, _OpenAIHandler)
        self.server_a = server_a

    def handle_error(self, request, client_address):
        """Suppress socketserver tracebacks of private interpreter handler state."""
        self.server_a.fail("interpreter_handler_failed")


def _serve(directory):
    """Run the private listeners; all three sent receipts and drained feeds close it."""
    server = _Server(("0.0.0.0", 8443))
    interpreter = _OpenAIServer(("0.0.0.0", 8080), server)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "server.crt", directory / "server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    worker = threading.Thread(target=interpreter.serve_forever, daemon=True)
    worker.start()
    try:
        server.serve_forever()
    finally:
        interpreter.shutdown()
        worker.join()
        interpreter.server_close()
        server.server_close()
    if server.failure is not None or not server.completed:
        print("ProArt fixture did not complete all three Jobs.", flush=True)
        return 1
    print("ProArt provider published one complete hello and completed E01/E02/G01 Jobs.", flush=True)
    return 0


def _healthcheck():
    """Check local listener readiness, not server identity or model health."""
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


def main():
    """Initialize run-local material, serve the nominal peer, or check its listeners."""
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "serve", "healthcheck"))
    parser.add_argument("directory", nargs="?", type=Path)
    arguments = parser.parse_args()
    if arguments.action == "healthcheck":
        return _healthcheck()
    if arguments.directory is None:
        parser.error("directory is required for init and serve")
    if arguments.action == "init":
        _initialize(arguments.directory)
        return 0
    return _serve(arguments.directory)


if __name__ == "__main__":
    raise SystemExit(main())
