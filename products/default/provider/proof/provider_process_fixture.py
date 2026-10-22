"""Own the default product peers and ephemeral trust for its runtime proof.

The fixture reuses production request constructors and validates its authored
Attempt lifecycle response through the production parser. It does not add a
test-only port to the provider process or persist generated keys in the checkout.
"""

from __future__ import annotations

import argparse
from base64 import b64decode, b64encode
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
from magnet_provider.attempt_read import (
    ATTEMPT_READ_RESPONSE_SCHEMA_ID,
    parse_attempt_read_response,
)
from magnet_provider.attempt_start import (
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    prepare_attempt_start,
)
from magnet_provider.canonical_json import (
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.execution_attempt_inventory import (
    EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID,
    MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
    render_execution_attempt_inventory_query,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.identity import (
    ANALYSIS_KIND_REF as E01_ANALYSIS_KIND_REF,
)
from magnet_provider_bindings.e_01_jvae_nmrexp.processor import (
    RESULT_SCHEMA_ID,
)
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
from magnet_provider_products.default import PRODUCT


_JOB_REF = "job:provider-e2e"
_PROVIDER_REF = "provider:fw-a"
_EXECUTION_ATTEMPT_REF = "execution_attempt:sha256:" + "2" * 64
_HELLO_DISPLAY_NAME = "Fixture provider"
_HELLO_SERVICE_DESCRIPTION = "Fixture service"
_FIRST_PROGRESS_DEADLINE_SECONDS = 60.0
_INTERPRETER_CONFIGURATIONS = {
    "e01": {
        "configuration_id": "provider-e2e-e01",
        "api_key": "fixture-e01",
        "model": "scripted-e01",
    },
    "e02": {
        "configuration_id": "provider-e2e-e02",
        "api_key": "fixture-e02-unused",
        "model": "scripted-e02",
    },
}
_PRODUCT_ANALYSIS_KIND_REFS = frozenset(
    implementation.identity.analysis_kind_ref
    for implementation in PRODUCT.implementations
)
_SOURCE_PATH = Path(
    "/reviewed-root/products/default/provider/proof/fixtures/"
    "mestrec_peak_table.txt"
)
_SEMANTIC_INPUT_PATH = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/runner/serve-check-input.json"
)


def _attempt_snapshot_document() -> dict[str, object]:
    document: dict[str, object] = {
        "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
        "job_ref": _JOB_REF,
        "job_state": "open",
        "schema_id": ATTEMPT_READ_RESPONSE_SCHEMA_ID,
        "state": "in_progress",
    }
    snapshot = parse_attempt_read_response(
        canonical_json_bytes(document),
        expected_execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
        expected_job_ref=_JOB_REF,
    )
    if (snapshot.attempt_state, snapshot.job_state) != ("in_progress", "open"):
        raise AssertionError("provider proof Attempt snapshot scenario drift")
    return document


def _initialize(output: Path) -> None:
    output.mkdir(mode=0o755, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError("fixture output directory must be empty")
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
    _write_tls_material(peer=peer, provider=provider)


def _write_interpreter_config(
    secret_root: Path,
    *,
    configuration_id: str,
    api_key: str,
    model: str,
) -> None:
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
        b'product_id = "default"\n\n'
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
    implementation_ref = implementation.identity.implementation_ref
    configuration_id = _INTERPRETER_CONFIGURATIONS[implementation_ref][
        "configuration_id"
    ]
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
    path.write_bytes(content)
    path.chmod(mode)


class _State:
    def __init__(self, *, unavailability_expected: bool) -> None:
        self.input = _SOURCE_PATH.read_bytes()
        if not self.input:
            raise ValueError("source fixture must be non-empty UTF-8 text")
        self.input.decode("utf-8", errors="strict")
        self.input_fingerprint = "sha256:" + sha256(self.input).hexdigest()
        self.provider_attempt_key: str | None = None
        self.progress_snapshots: list[tuple[AttemptProgressPhase, str | None]] = []
        self.feed_views: list[bool] = []
        # Startup presence remains the scenario obligation after the host removes
        # the live marker. The OpenAI thread records monotonic outage evidence
        # before a later completion thread reads it.
        self.unavailability_expected = unavailability_expected
        self.unavailability_observed = False

    def expected_progress_snapshots(
        self,
    ) -> tuple[tuple[AttemptProgressPhase, str | None], ...]:
        if not self.unavailability_expected:
            return (
                (AttemptProgressPhase.PREPARING, None),
                (AttemptProgressPhase.RUNNING, None),
            )
        return (
            (AttemptProgressPhase.PREPARING, None),
            (
                AttemptProgressPhase.PREPARING,
                "interpreter_endpoints_exhausted",
            ),
            (
                AttemptProgressPhase.RUNNING,
                "interpreter_endpoints_exhausted",
            ),
            (AttemptProgressPhase.RUNNING, None),
        )


class _BaseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_arguments: object) -> None:
        # BaseHTTPRequestHandler logs caller-controlled targets by default.
        # Suppress them because this lane deliberately keeps private inputs out
        # of both terminal output and retained Docker logs.
        return

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValueError
        length = int(raw_length)
        if not 0 < length <= 2 * 1024 * 1024:
            raise ValueError
        return self.rfile.read(length)

    def _send_json(self, value: JsonValue) -> None:
        raw = canonical_json_bytes(value)
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_error(self) -> None:
        raw = b"fixture rejected request\n"
        self.send_response(500)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Type", "text/plain")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def _send_unavailable(self) -> None:
        raw = b"fixture dependency unavailable\n"
        self.send_response(503)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Content-Type", "text/plain")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)


class _ServerAHandler(_BaseHandler):
    server: "_ServerAServer"

    def do_GET(self) -> None:
        try:
            self._require_signature(body=False)
            target = urlsplit(self.path)
            if target.path == "/provider/v1/jobs":
                self._send_json(self._feed(target.query))
                return
            if target.path == "/provider/v1/execution-attempts":
                self._send_json(self._attempt_inventory(target.query))
                return
            if unquote(target.path) == f"/provider/v1/jobs/{_JOB_REF}/input":
                self._send_json(self._input())
                return
            if unquote(target.path) == (
                f"/provider/v1/execution-attempts/{_EXECUTION_ATTEMPT_REF}"
            ):
                self._send_json(self._attempt())
                return
            raise ValueError("unexpected_get_target")
        except Exception:
            # This peer is an assertion boundary, not an error echo. Collapse
            # private request details into one stable failure for the host lane.
            self.server.fail("invalid_server_a_get")
            self._send_error()

    def do_POST(self) -> None:
        try:
            target = urlsplit(self.path)
            self._require_signature(body=True)
            body, document = self._read_json()
            if target.path == "/provider/v1/hello":
                self._hello(body)
                return
            if target.path == "/provider/v1/execution-attempts/start":
                self._start(body, document)
                return
            if target.path == "/provider/v1/execution-attempts/complete":
                self._complete(body, document)
                return
            raise ValueError("unexpected_post_target")
        except Exception:
            # The fixture records only a bounded classification; signed bodies,
            # interpreter prompts, and model input must not enter test logs.
            self.server.fail("invalid_peer_post")
            self._send_error()

    def _hello(self, body: bytes) -> None:
        expected = prepare_provider_hello(
            provider_ref=_PROVIDER_REF,
            display_name=_HELLO_DISPLAY_NAME,
            description=_HELLO_SERVICE_DESCRIPTION,
            analysis_offerings=tuple(
                ProviderHelloAnalysisOffering(
                    analysis_kind_ref=implementation.identity.analysis_kind_ref,
                    description=implementation.hello_description_path.read_text(
                        encoding="utf-8"
                    ),
                )
                for implementation in PRODUCT.implementations
            ),
        )
        if expected.canonical_body != body:
            raise ValueError
        self._send_json(
            {
                "accepted_at": "2026-07-17T01:00:00Z",
                "provider_ref": _PROVIDER_REF,
                "schema_id": PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
            }
        )
        self.server.observe_hello()

    def do_PUT(self) -> None:
        try:
            self._require_signature(body=True)
            target = urlsplit(self.path)
            if unquote(target.path) != (
                f"/provider/v1/execution-attempts/"
                f"{_EXECUTION_ATTEMPT_REF}/progress"
            ):
                raise ValueError("unexpected_put_target")
            body, document = self._read_json()
            self._progress(body, document)
        except Exception:
            self.server.fail("invalid_server_a_put")
            self._send_error()

    def _feed(self, raw_query: str) -> dict[str, object]:
        fields = parse_qsl(raw_query, keep_blank_values=True, strict_parsing=True)
        if len(fields) != 3 or len(dict(fields)) != 3:
            raise ValueError("invalid_feed_query_shape")
        query = dict(fields)
        analysis_kind_ref = query.get("analysis_kind_ref")
        if (
            analysis_kind_ref not in _PRODUCT_ANALYSIS_KIND_REFS
            or query.get("limit") != "10"
            or query.get("has_provider_execution_attempt") not in {"true", "false"}
        ):
            raise ValueError("invalid_feed_query_value")
        has_provider_execution_attempt = (
            query["has_provider_execution_attempt"] == "true"
        )
        if analysis_kind_ref != E01_ANALYSIS_KIND_REF:
            return {
                "analysis_kind_ref": analysis_kind_ref,
                "has_provider_execution_attempt": has_provider_execution_attempt,
                "jobs": [],
                "next_cursor": None,
                "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID,
            }

        state = self.server.state
        expected_initial_views = (True, False)
        if len(state.feed_views) < len(expected_initial_views):
            expected_view = expected_initial_views[len(state.feed_views)]
            if has_provider_execution_attempt is not expected_view:
                raise ValueError("invalid_initial_feed_view_order")
        state.feed_views.append(has_provider_execution_attempt)
        job_is_visible = (
            state.provider_attempt_key is not None
        ) is has_provider_execution_attempt
        return {
            "analysis_kind_ref": E01_ANALYSIS_KIND_REF,
            "has_provider_execution_attempt": has_provider_execution_attempt,
            "jobs": [
                {
                    "analysis_kind_ref": E01_ANALYSIS_KIND_REF,
                    "created_at": "2026-07-17T01:00:00Z",
                    "input_byte_length": len(state.input),
                    "input_fingerprint": state.input_fingerprint,
                    "input_schema_id": JOB_INPUT_SCHEMA_ID,
                    "job_ref": _JOB_REF,
                }
            ] if job_is_visible else [],
            "next_cursor": None,
            "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID,
        }

    def _attempt_inventory(self, raw_query: str) -> dict[str, object]:
        expected_query = render_execution_attempt_inventory_query(
            limit=MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
        ).decode("ascii")
        if raw_query != expected_query:
            raise ValueError("invalid_attempt_inventory_query_value")
        return {
            "attempts": [],
            "next_cursor": None,
            "schema_id": EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID,
        }

    def _input(self) -> dict[str, object]:
        state = self.server.state
        return {
            "canonical_input_base64": b64encode(state.input).decode("ascii"),
            "input_byte_length": len(state.input),
            "input_fingerprint": state.input_fingerprint,
            "input_schema_id": JOB_INPUT_SCHEMA_ID,
            "job_ref": _JOB_REF,
            "schema_id": JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
        }

    def _attempt(self) -> dict[str, object]:
        if self.server.state.provider_attempt_key is None:
            raise ValueError("attempt_not_started")
        document = _attempt_snapshot_document()
        self.server.observe_attempt_snapshot()
        return document

    def _start(self, body: bytes, document: object) -> None:
        if type(document) is not dict:
            raise ValueError
        # Although the production endpoint may replay, this fixture always
        # returns a fresh-start receipt. Accepting another start would stop this
        # lane from proving recovery inside the one admitted Attempt.
        if self.server.state.provider_attempt_key is not None:
            raise ValueError("attempt_already_started")
        prepared = prepare_attempt_start(
            job_ref=document.get("job_ref"),
            provider_ref=_PROVIDER_REF,
            provider_attempt_key=document.get("provider_attempt_key"),
        )
        if prepared.canonical_body != body or prepared.job_ref != _JOB_REF:
            raise ValueError
        self.server.state.provider_attempt_key = prepared.provider_attempt_key
        self._send_json(
            {
                "analysis_kind_ref": E01_ANALYSIS_KIND_REF,
                "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
                "job_ref": _JOB_REF,
                "provider_ref": _PROVIDER_REF,
                "replayed": False,
                "schema_id": ATTEMPT_START_RESPONSE_SCHEMA_ID,
                "started_at": "2026-07-17T01:00:01Z",
                "state": "in_progress",
            }
        )

    def _complete(self, body: bytes, document: object) -> None:
        if type(document) is not dict:
            raise ValueError
        canonical_result = b64decode(
            document.get("canonical_result_base64"),
            validate=True,
        )
        prepared = prepare_attempt_complete(
            execution_attempt_ref=document.get("execution_attempt_ref"),
            result_schema_id=document.get("result_schema_id"),
            canonical_result=canonical_result,
        )
        result = json.loads(canonical_result)
        if (
            prepared.canonical_body != body
            or prepared.execution_attempt_ref != _EXECUTION_ATTEMPT_REF
            or prepared.result_schema_id != RESULT_SCHEMA_ID
            or type(result) is not dict
            or result.get("provider_attempt_key")
            != self.server.state.provider_attempt_key
            or tuple(self.server.state.progress_snapshots)
            != self.server.state.expected_progress_snapshots()
            or (
                self.server.state.unavailability_expected
                and not self.server.state.unavailability_observed
            )
        ):
            raise ValueError
        result_fingerprint = "sha256:" + sha256(canonical_result).hexdigest()
        result_ref_material = canonical_json_bytes(
            {
                "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
                "result_fingerprint": result_fingerprint,
                "result_schema_id": RESULT_SCHEMA_ID,
            }
        )
        self._send_json(
            {
                "analysis_result_ref": (
                    "analysis_result:sha256:"
                    + sha256(result_ref_material).hexdigest()
                ),
                "committed_at": "2026-07-17T01:00:02Z",
                "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
                "replayed": False,
                "result_byte_length": len(canonical_result),
                "result_fingerprint": result_fingerprint,
                "result_schema_id": RESULT_SCHEMA_ID,
                "schema_id": ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
            }
        )
        self.server.observe_completion()

    def _progress(self, body: bytes, document: object) -> None:
        """Require each complete progress snapshot in scenario order."""

        if type(document) is not dict:
            raise ValueError
        phase = AttemptProgressPhase(document.get("phase"))
        prepared = prepare_attempt_progress(
            execution_attempt_ref=_EXECUTION_ATTEMPT_REF,
            phase=phase,
            condition_code=document.get("condition_code"),
        )
        snapshot = (phase, prepared.condition_code)
        snapshots = (*self.server.state.progress_snapshots, snapshot)
        expected = self.server.state.expected_progress_snapshots()
        if (
            prepared.canonical_body != body
            or len(snapshots) > len(expected)
            or snapshots != expected[: len(snapshots)]
        ):
            raise ValueError
        self.server.state.progress_snapshots = list(snapshots)
        self._send_json(
            {
                "condition_code": prepared.condition_code,
                "execution_attempt_ref": _EXECUTION_ATTEMPT_REF,
                "phase": phase.value,
                "schema_id": ATTEMPT_PROGRESS_RESPONSE_SCHEMA_ID,
                "updated_at": "2026-07-17T01:00:01.500000Z",
            }
        )
        self.server.observe_progress()

    def _require_signature(self, *, body: bool) -> None:
        # Upstream-verifier contract tests own cryptographic RFC 9421 parity.
        # This lane only proves that production composition sends the signed
        # request class; duplicating the sibling verifier here would fork it.
        required = {"Host", "Signature", "Signature-Input"}
        if body:
            required |= {"Content-Digest", "Content-Type"}
        if any(not self.headers.get(name) for name in required):
            raise ValueError

    def _read_json(self) -> tuple[bytes, object]:
        raw = self._read_body()
        return raw, parse_canonical_json_bytes(raw)


class _OpenAIHandler(_BaseHandler):
    server: "_OpenAIServer"

    def do_POST(self) -> None:
        try:
            if urlsplit(self.path).path != "/v1/chat/completions":
                raise ValueError("unexpected_openai_target")
            expected_authorization = self.server.expected_authorization
            if self.headers.get("Authorization") != expected_authorization:
                raise ValueError("invalid_fixture_authorization")
            json.loads(self._read_body())
            # Validate the target, credential, and JSON before honoring the
            # host-owned fault control, then record evidence before responding.
            if self.server.unavailability_marker.is_file():
                self.server.server_a.state.unavailability_observed = True
                self._send_unavailable()
                return
            semantic_input = json.loads(_SEMANTIC_INPUT_PATH.read_bytes())
            self._send_json(
                {
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "function": {
                                            "arguments": json.dumps(
                                                {
                                                    "value": semantic_input,
                                                    "verbosity": "max",
                                                }
                                            ),
                                            "name": "submit_interpretation",
                                        },
                                        "id": "provider-e2e-call",
                                        "type": "function",
                                    }
                                ],
                            }
                        }
                    ]
                }
            )
        except Exception:
            self.server.fail("invalid_openai_post")
            self._send_error()


class _ServerAServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        unavailability_expected: bool,
    ) -> None:
        super().__init__(address, _ServerAHandler)
        self.state = _State(unavailability_expected=unavailability_expected)
        self.failure: str | None = None
        self.completed = False
        self._hello_observed = False
        self._job_completed = False
        self._first_progress_observed = threading.Event()
        self._first_progress_deadline_armed = False
        self._observation_lock = threading.Lock()

    def fail(self, reason: str) -> None:
        with self._observation_lock:
            if self.failure is not None:
                return
            self.failure = reason
        threading.Thread(target=self.shutdown, daemon=True).start()

    def observe_attempt_snapshot(self) -> None:
        with self._observation_lock:
            if (
                self._first_progress_deadline_armed
                or self.failure is not None
                or self.completed
            ):
                return
            self._first_progress_deadline_armed = True
        threading.Thread(
            target=self._require_first_progress,
            daemon=True,
        ).start()

    def observe_progress(self) -> None:
        self._first_progress_observed.set()

    def _require_first_progress(
        self,
        timeout_seconds: float = _FIRST_PROGRESS_DEADLINE_SECONDS,
    ) -> None:
        if self._first_progress_observed.wait(timeout_seconds):
            return
        with self._observation_lock:
            closed = self.failure is not None or self.completed
        if not closed:
            self.fail("first_progress_not_observed_after_attempt_snapshot")

    def observe_hello(self) -> None:
        self._observe(hello=True)

    def observe_completion(self) -> None:
        self._observe(hello=False)

    def _observe(self, *, hello: bool) -> None:
        with self._observation_lock:
            if hello:
                self._hello_observed = True
            else:
                self._job_completed = True
            if self.completed or not (
                self._hello_observed and self._job_completed
            ):
                return
            self.completed = True
        threading.Thread(target=self.shutdown, daemon=True).start()


class _OpenAIServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        server_a: _ServerAServer,
        unavailability_marker: Path,
        expected_authorization: str,
    ) -> None:
        super().__init__(address, _OpenAIHandler)
        self.server_a = server_a
        self.unavailability_marker = unavailability_marker
        self.expected_authorization = expected_authorization

    def fail(self, reason: str) -> None:
        self.server_a.fail(reason)


def _serve(*, directory: Path, unavailability_marker: Path) -> int:
    # Sample the proof obligation before either server starts. The OpenAI server
    # retains the path solely as the live availability control.
    server = _ServerAServer(
        ("0.0.0.0", 8443),
        unavailability_expected=unavailability_marker.is_file(),
    )
    openai_server = _OpenAIServer(
        ("0.0.0.0", 8080),
        server,
        unavailability_marker,
        "Bearer " + _INTERPRETER_CONFIGURATIONS["e01"]["api_key"],
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "server.crt", directory / "server.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    openai_thread = threading.Thread(
        target=openai_server.serve_forever,
        daemon=True,
    )
    openai_thread.start()
    try:
        server.serve_forever()
    finally:
        openai_server.shutdown()
        openai_thread.join()
        openai_server.server_close()
        server.server_close()
    if server.failure is not None:
        print(f"provider-e2e fixture failed: {server.failure}", flush=True)
        return 1
    if not server.completed:
        print("provider-e2e fixture stopped before completion", flush=True)
        return 1
    print(
        "provider process published hello and completed one E01 Job",
        flush=True,
    )
    return 0


def _healthcheck() -> int:
    try:
        # This only proves that both local listeners are ready. The mounted CA
        # supplies trust; the provider's first HTTPS exchange proves the peer.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with (
            socket.create_connection(("127.0.0.1", 8443), timeout=2) as connection,
            context.wrap_socket(connection, server_hostname="fixture"),
        ):
            pass
        with socket.create_connection(("127.0.0.1", 8080), timeout=2):
            return 0
    except OSError:
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "serve", "healthcheck"))
    parser.add_argument("directory", nargs="?", type=Path)
    parser.add_argument("unavailability_marker", nargs="?", type=Path)
    arguments = parser.parse_args()
    if arguments.action == "healthcheck":
        return _healthcheck()
    if arguments.directory is None:
        parser.error("directory is required for init and serve")
    if arguments.action == "init":
        if arguments.unavailability_marker is not None:
            parser.error("unavailability marker is valid only for serve")
        _initialize(arguments.directory)
        return 0
    if (
        arguments.unavailability_marker is None
        or not arguments.unavailability_marker.is_absolute()
    ):
        parser.error("absolute unavailability marker is required for serve")
    return _serve(
        directory=arguments.directory,
        unavailability_marker=arguments.unavailability_marker,
    )


if __name__ == "__main__":
    raise SystemExit(main())
