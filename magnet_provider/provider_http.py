"""Deliver provider lifecycle operations over bounded, signed HTTPS.

This adapter owns request signing, wire-envelope validation, bounded response
reads, and commit-certainty classification. Callers retain lifecycle retry,
hold, reconciliation, and caller-visible outcome policy.
"""

from __future__ import annotations

import asyncio
from base64 import urlsafe_b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
from ipaddress import IPv6Address, ip_address
import math
import re
from secrets import token_bytes
from urllib.parse import quote, urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx

from magnet_provider._nmr_api_failures import FailureInterpretation, interpret_problem

import magnet_provider.provider_events as _events
from http_sf import ser as serialize_structured_field

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.attempt_outcome import (
    MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES,
    MAX_ATTEMPT_FAIL_RESPONSE_BYTES,
    PreparedAttemptComplete,
    PreparedAttemptFail,
)
from magnet_provider.attempt_read import MAX_ATTEMPT_READ_RESPONSE_BYTES
from magnet_provider.attempt_progress import (
    MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES,
    PreparedAttemptProgress,
)
from magnet_provider.attempt_start import (
    MAX_ATTEMPT_START_RESPONSE_BYTES,
    PreparedAttemptStart,
    is_execution_attempt_ref,
)
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.execution_attempt_inventory import (
    MAX_EXECUTION_ATTEMPT_INVENTORY_RESPONSE_BYTES,
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
    parse_execution_attempt_inventory_page,
    render_execution_attempt_inventory_query,
)
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.http_response import best_effort_release_response
from magnet_provider.job_input import MAX_JOB_INPUT_READ_RESPONSE_BYTES
from magnet_provider.provider_hello import (
    MAX_PROVIDER_HELLO_RESPONSE_BYTES,
    PreparedProviderHello,
    ProviderHelloError,
    ProviderHelloUnavailable,
    parse_provider_hello_response,
)
from magnet_provider.provider_event_logging import ProviderEventLogging
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID
from magnet_provider.job_feed import (
    MAX_JOB_FEED_RESPONSE_BYTES,
    JobFeedPage,
    JobFeedUnavailable,
    parse_job_feed_page,
    render_job_feed_query,
)
from magnet_provider.resource_ref import is_job_ref
from magnet_provider.signing_identity import is_credential_ref
from magnet_provider.text_provenance import ApiDiagnosticText


_JOB_INPUT_PATH = "/provider/v1/jobs/{job_ref}/input"
_JOB_FEED_PATH = "/provider/v1/jobs"
_PROVIDER_HELLO_PATH = "/provider/v1/hello"
_ATTEMPT_START_PATH = "/provider/v1/execution-attempts/start"
_ATTEMPT_INVENTORY_PATH = "/provider/v1/execution-attempts"
_ATTEMPT_READ_PATH = "/provider/v1/execution-attempts/{execution_attempt_ref}"
_ATTEMPT_COMPLETE_PATH = "/provider/v1/execution-attempts/complete"
_ATTEMPT_FAIL_PATH = "/provider/v1/execution-attempts/fail"
_ATTEMPT_PROGRESS_PATH = (
    "/provider/v1/execution-attempts/{execution_attempt_ref}/progress"
)
_JOB_INPUT_QUERY_FIELD = "analysis_kind_ref"
_MAX_PROBLEM_BYTES = 4_096
_JSON_CONTENT_TYPE = "application/json"
_PROBLEM_CONTENT_TYPE = "application/problem+json"
_SIGNATURE_LABEL = "sig-operation"
_SIGNATURE_TAG = "nmr-api-v1"
_SIGNATURE_LIFETIME_SECONDS = 300
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_REQUEST_BODY_TIMEOUT_STATUS = 408


@dataclass(frozen=True, slots=True)
class _ProblemProfile:
    problem_type: str
    failure_reason: _provider_protocol.ProviderProtocolFailureReason | None


# The historical projection proves the unmigrated (status, problem type)
# pairs below. The shared client owns current 403 validation. Presentation and
# diagnostics remain separate from provider-local lifecycle classification.
_PROBLEM_PROFILES = {
    400: _ProblemProfile(
        "urn:nmr-api:problem:bad-request",
        _provider_protocol.ProviderProtocolFailureReason.BAD_REQUEST,
    ),
    401: _ProblemProfile(
        "urn:nmr-api:problem:authentication-failed",
        _provider_protocol.ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
    ),
    404: _ProblemProfile(
        "urn:nmr-api:problem:not-found",
        None,
    ),
    _REQUEST_BODY_TIMEOUT_STATUS: _ProblemProfile(
        "urn:nmr-api:problem:request-body-timeout",
        None,
    ),
    409: _ProblemProfile(
        "urn:nmr-api:problem:operation-conflict",
        None,
    ),
    413: _ProblemProfile(
        "urn:nmr-api:problem:request-content-too-large",
        _provider_protocol.ProviderProtocolFailureReason.BAD_REQUEST,
    ),
    414: _ProblemProfile(
        "urn:nmr-api:problem:uri-too-long",
        _provider_protocol.ProviderProtocolFailureReason.BAD_REQUEST,
    ),
    431: _ProblemProfile(
        "urn:nmr-api:problem:request-header-fields-too-large",
        _provider_protocol.ProviderProtocolFailureReason.BAD_REQUEST,
    ),
}


@dataclass(frozen=True, slots=True, kw_only=True)
class _ProblemDiagnostic:
    code: str
    detail: ApiDiagnosticText


@dataclass(frozen=True, slots=True, kw_only=True)
class _ValidatedProblem:
    """One recognized API problem and any independently usable diagnostic."""

    profile: _ProblemProfile
    diagnostic: _ProblemDiagnostic | None


# API-owned 500/503 and edge-owned 502/504 do not supply an authoritative
# operation result, so the adapter classifies them as unavailable. The edge
# deliberately replaces upstream failures, so its response body cannot satisfy
# the API's problem-document contract. Status is sufficient for availability,
# but never proves that a mutation did not commit before the failure reached it.
_UNAVAILABLE_RESPONSE_STATUSES = frozenset({500, 502, 503, 504})


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderHttpProfile:
    """Validate a signed Server A request profile without owning a transport."""

    origin: str
    credential_ref: str
    private_key: Ed25519PrivateKey = field(repr=False)
    http_io_timeout_seconds: float
    authority: str = field(init=False)

    def __post_init__(self) -> None:
        origin, authority = _canonical_https_origin(self.origin)
        if not is_credential_ref(self.credential_ref):
            raise ValueError("credential_ref must be a bounded credential reference")
        if not isinstance(self.private_key, Ed25519PrivateKey):
            raise TypeError("private_key must be an Ed25519 private key")
        timeout = _require_http_io_timeout(self.http_io_timeout_seconds)
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "authority", authority)
        object.__setattr__(self, "http_io_timeout_seconds", timeout)


class ProviderHttpClient:
    """Implement provider API ports over one signed HTTPS profile.

    The supplied AsyncClient is dedicated to this adapter and remains owned by
    the composition root. That root also owns its TLS trust, proxy, pool, phase
    timeouts, and closure; this class owns each response stream and HTTP-I/O
    deadline. Local request validation and signing happen before that deadline.
    Lifecycle delivery methods translate HTTP transport failures into closed
    availability or commit-certainty facts, so lifecycle code does not infer
    mutation certainty from HTTP-library exceptions.

    Each body-bearing operation requires its exact prepared command before
    signing. The command bodies deliberately share transport fields, so
    structural compatibility alone cannot prove that a body belongs on a
    particular mutation route.
    """

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        profile: ProviderHttpProfile,
        clock: Callable[[], int],
        nonce_source: Callable[[], bytes] | None = None,
    ) -> None:
        if type(profile) is not ProviderHttpProfile:
            raise TypeError("profile must be an exact ProviderHttpProfile")
        self._http_client = http_client
        self._profile = profile
        self._clock = clock
        self._response_cleanup_tasks: set[asyncio.Task[None]] = set()
        self._nonce_source = (
            (lambda: token_bytes(16)) if nonce_source is None else nonce_source
        )

    @property
    def contract_id(self) -> str:
        """Return the provider HTTP contract implemented by this adapter."""

        return PROVIDER_HTTP_CONTRACT_ID

    @property
    def origin(self) -> str:
        """Return the canonical destination identity used for signed requests."""

        return self._profile.origin

    async def publish_hello(
        self,
        command: PreparedProviderHello,
        /,
    ) -> datetime | ProviderHelloUnavailable:
        """Publish one complete presentation or report delivery unavailability."""

        if type(command) is not PreparedProviderHello:
            raise TypeError("command must be an exact PreparedProviderHello")
        request = self._signed_request(
            method="POST",
            path=_PROVIDER_HELLO_PATH,
            query=b"",
            body=command.canonical_body,
        )
        try:
            status, headers, body = await self._send(
                request,
                success_limit=MAX_PROVIDER_HELLO_RESPONSE_BYTES,
            )
        except (httpx.TransportError, TimeoutError):
            return ProviderHelloUnavailable()
        if status == 200:
            if not _has_valid_success_envelope(headers):
                raise ProviderHelloError("invalid_success_envelope")
            return parse_provider_hello_response(body, command=command)
        problem = _observe_problem_response(
            status, headers, body, operation="provider_hello"
        )
        if _is_unavailable_response(status, problem):
            return ProviderHelloUnavailable()
        reason = (
            "request_rejected" if problem is not None else "unexpected_response"
        )
        raise ProviderHelloError(reason)

    async def read_job_feed_page(
        self,
        *,
        analysis_kind_ref: str,
        has_provider_execution_attempt: bool,
        limit: int,
        cursor: str | None,
    ) -> JobFeedPage | JobFeedUnavailable | _provider_protocol.ProviderProtocolFailure:
        query = render_job_feed_query(
            analysis_kind_ref=analysis_kind_ref,
            has_provider_execution_attempt=has_provider_execution_attempt,
            limit=limit,
            cursor=cursor,
        )
        request = self._signed_request(
            method="GET",
            path=_JOB_FEED_PATH,
            query=query,
        )
        try:
            status, headers, body = await self._send(
                request,
                success_limit=MAX_JOB_FEED_RESPONSE_BYTES,
            )
        except (httpx.TransportError, TimeoutError):
            return JobFeedUnavailable()

        if status == 200:
            if not _has_valid_success_envelope(headers):
                return _provider_protocol.ProviderProtocolFailure(
                    (
                        _provider_protocol.ProviderProtocolFailureReason
                        .INVALID_SUCCESS_ENVELOPE
                    ),
                    (
                        _provider_protocol.ExecutionAttemptCommitCertainty
                        .PROVEN_NOT_COMMITTED
                    ),
                )
            return parse_job_feed_page(
                body,
                analysis_kind_ref=analysis_kind_ref,
                has_provider_execution_attempt=has_provider_execution_attempt,
                limit=limit,
            )
        problem = _observe_problem_response(
            status, headers, body, operation="jobs_list"
        )
        if _is_unavailable_response(status, problem):
            return JobFeedUnavailable()
        return _protocol_failure(
            problem,
            unexpected_certainty=(
                _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
            ),
        )

    async def read_job_input(
        self,
        *,
        job_ref: str,
        analysis_kind_ref: str,
    ) -> (
        bytes
        | _provider_protocol.ProviderJobNotFound
        | _provider_protocol.JobInputReadUnavailable
        | _provider_protocol.ProviderProtocolFailure
    ):
        if not is_job_ref(job_ref):
            raise ValueError("job_ref must be a bounded job reference")
        query = _job_input_query(analysis_kind_ref)
        path = _JOB_INPUT_PATH.format(job_ref=job_ref)
        return await self._body_read(
            operation="job_input_read",
            path=path,
            query=query,
            success_limit=MAX_JOB_INPUT_READ_RESPONSE_BYTES,
            unavailable=_provider_protocol.JobInputReadUnavailable(),
            not_found=_provider_protocol.ProviderJobNotFound(),
        )

    async def read_execution_attempt_inventory_page(
        self,
        *,
        limit: int,
        cursor: str | None,
    ) -> (
        ExecutionAttemptInventoryPage
        | ExecutionAttemptInventoryUnavailable
        | _provider_protocol.ProviderProtocolFailure
    ):
        """Read one exact provider-owned in-progress Attempt page."""

        query = render_execution_attempt_inventory_query(
            limit=limit,
            cursor=cursor,
        )
        request = self._signed_request(
            method="GET",
            path=_ATTEMPT_INVENTORY_PATH,
            query=query,
        )
        try:
            status, headers, body = await self._send(
                request,
                success_limit=MAX_EXECUTION_ATTEMPT_INVENTORY_RESPONSE_BYTES,
            )
        except (httpx.TransportError, TimeoutError):
            return ExecutionAttemptInventoryUnavailable()
        if status == 200:
            if not _has_valid_success_envelope(headers):
                return _provider_protocol.ProviderProtocolFailure(
                    (
                        _provider_protocol.ProviderProtocolFailureReason
                        .INVALID_SUCCESS_ENVELOPE
                    ),
                    (
                        _provider_protocol.ExecutionAttemptCommitCertainty
                        .PROVEN_NOT_COMMITTED
                    ),
                )
            return parse_execution_attempt_inventory_page(body, limit=limit)
        problem = _observe_problem_response(
            status, headers, body, operation="execution_attempts_list"
        )
        if _is_unavailable_response(status, problem):
            return ExecutionAttemptInventoryUnavailable()
        return _protocol_failure(
            problem,
            unexpected_certainty=(
                _provider_protocol.ExecutionAttemptCommitCertainty
                .PROVEN_NOT_COMMITTED
            ),
        )

    async def start_attempt(
        self,
        command: PreparedAttemptStart,
        /,
    ) -> (
        bytes
        | _provider_protocol.ProviderJobNotFound
        | _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ):
        if type(command) is not PreparedAttemptStart:
            raise TypeError("command must be an exact PreparedAttemptStart")
        return await self._attempt_mutation(
            operation="execution_attempt_start",
            method="POST",
            path=_ATTEMPT_START_PATH,
            body=command.canonical_body,
            success_limit=MAX_ATTEMPT_START_RESPONSE_BYTES,
            not_found=_provider_protocol.ProviderJobNotFound(),
        )

    async def read_execution_attempt(
        self,
        execution_attempt_ref: str,
        /,
    ) -> (
        bytes
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptReadUnavailable
        | _provider_protocol.ProviderProtocolFailure
    ):
        """Read one owned lifecycle snapshot without mutation ambiguity."""

        if not is_execution_attempt_ref(execution_attempt_ref):
            raise ValueError(
                "execution_attempt_ref must be a canonical execution-attempt reference"
            )
        path = _ATTEMPT_READ_PATH.format(
            execution_attempt_ref=execution_attempt_ref,
        )
        return await self._body_read(
            operation="execution_attempt_read",
            path=path,
            query=b"",
            success_limit=MAX_ATTEMPT_READ_RESPONSE_BYTES,
            unavailable=_provider_protocol.ExecutionAttemptReadUnavailable(),
            not_found=_provider_protocol.ExecutionAttemptNotFound(),
        )

    async def _body_read(
        self,
        *,
        operation: str,
        path: str,
        query: bytes,
        success_limit: int,
        unavailable: (
            _provider_protocol.JobInputReadUnavailable
            | _provider_protocol.ExecutionAttemptReadUnavailable
        ),
        not_found: (
            _provider_protocol.ProviderJobNotFound
            | _provider_protocol.ExecutionAttemptNotFound
        ),
    ) -> (
        bytes
        | _provider_protocol.JobInputReadUnavailable
        | _provider_protocol.ExecutionAttemptReadUnavailable
        | _provider_protocol.ProviderJobNotFound
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ProviderProtocolFailure
    ):
        """Project the shared signed-read transport without domain parsing."""

        request = self._signed_request(method="GET", path=path, query=query)
        try:
            status, headers, body = await self._send(
                request,
                success_limit=success_limit,
            )
        except (httpx.TransportError, TimeoutError):
            return unavailable

        if status == 200:
            if not _has_valid_success_envelope(headers):
                return _provider_protocol.ProviderProtocolFailure(
                    (
                        _provider_protocol.ProviderProtocolFailureReason
                        .INVALID_SUCCESS_ENVELOPE
                    ),
                    (
                        _provider_protocol.ExecutionAttemptCommitCertainty
                        .PROVEN_NOT_COMMITTED
                    ),
                )
            return body
        problem = _observe_problem_response(status, headers, body, operation=operation)
        if _is_unavailable_response(status, problem):
            return unavailable
        if status == 404 and problem is not None:
            return not_found
        return _protocol_failure(
            problem,
            unexpected_certainty=(
                _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
            ),
        )

    async def complete_attempt(
        self,
        command: PreparedAttemptComplete,
        /,
    ) -> (
        bytes
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ):
        if type(command) is not PreparedAttemptComplete:
            raise TypeError("command must be an exact PreparedAttemptComplete")
        return await self._attempt_mutation(
            operation="execution_attempt_complete",
            method="POST",
            path=_ATTEMPT_COMPLETE_PATH,
            body=command.canonical_body,
            success_limit=MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES,
            not_found=_provider_protocol.ExecutionAttemptNotFound(),
        )

    async def fail_attempt(
        self,
        command: PreparedAttemptFail,
        /,
    ) -> (
        bytes
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ):
        if type(command) is not PreparedAttemptFail:
            raise TypeError("command must be an exact PreparedAttemptFail")
        return await self._attempt_mutation(
            operation="execution_attempt_fail",
            method="POST",
            path=_ATTEMPT_FAIL_PATH,
            body=command.canonical_body,
            success_limit=MAX_ATTEMPT_FAIL_RESPONSE_BYTES,
            not_found=_provider_protocol.ExecutionAttemptNotFound(),
        )

    async def report_attempt_progress(
        self,
        command: PreparedAttemptProgress,
        /,
    ) -> (
        bytes
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ):
        """Send one signed progress PUT; report transport commit uncertainty."""

        if type(command) is not PreparedAttemptProgress:
            raise TypeError(
                "command must be an exact PreparedAttemptProgress"
            )
        return await self._attempt_mutation(
            operation="execution_attempt_progress",
            method="PUT",
            path=_ATTEMPT_PROGRESS_PATH.format(
                execution_attempt_ref=command.execution_attempt_ref,
            ),
            body=command.canonical_body,
            success_limit=MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES,
            not_found=_provider_protocol.ExecutionAttemptNotFound(),
        )

    async def _attempt_mutation(
        self,
        *,
        operation: str,
        method: str,
        path: str,
        body: bytes,
        success_limit: int,
        not_found: (
            _provider_protocol.ProviderJobNotFound
            | _provider_protocol.ExecutionAttemptNotFound
        ),
    ) -> (
        bytes
        | _provider_protocol.ProviderJobNotFound
        | _provider_protocol.ExecutionAttemptNotFound
        | _provider_protocol.ExecutionAttemptUnavailable
        | _provider_protocol.ExecutionAttemptConflict
        | _provider_protocol.ProviderProtocolFailure
    ):
        """Send one signed mutation and retain whether it may have committed."""

        request = self._signed_request(
            method=method,
            path=path,
            query=b"",
            body=body,
        )
        try:
            status, headers, response_body = await self._send(
                request,
                success_limit=success_limit,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return _provider_protocol.ExecutionAttemptUnavailable(
                _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
            )
        except (httpx.TransportError, TimeoutError):
            return _provider_protocol.ExecutionAttemptUnavailable(
                _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            )

        if status == 200:
            if not _has_valid_success_envelope(headers):
                return _provider_protocol.ProviderProtocolFailure(
                    (
                        _provider_protocol.ProviderProtocolFailureReason
                        .INVALID_SUCCESS_ENVELOPE
                    ),
                    _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                )
            return response_body
        problem = _observe_problem_response(
            status, headers, response_body, operation=operation
        )
        if _is_unavailable_response(status, problem):
            certainty = (
                _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                if status == _REQUEST_BODY_TIMEOUT_STATUS
                else _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            )
            return _provider_protocol.ExecutionAttemptUnavailable(
                certainty
            )
        if status == 404 and problem is not None:
            return not_found
        if status == 409 and problem is not None:
            return _provider_protocol.ExecutionAttemptConflict()
        return _protocol_failure(
            problem,
            unexpected_certainty=(
                _provider_protocol.ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
        )

    def _signed_request(
        self,
        *,
        method: str,
        path: str,
        query: bytes,
        body: bytes | None = None,
    ) -> httpx.Request:
        """Build a request whose target and optional body are signed exactly."""

        if not path.startswith("/") or "?" in path:
            raise ValueError("signed request path must be absolute and query-free")
        try:
            path_bytes = path.encode("ascii")
            query_text = query.decode("ascii")
        except UnicodeError:
            raise ValueError("signed request target must be ASCII") from None
        raw_target = path_bytes + (b"?" + query if query else b"")
        url = self._profile.origin + raw_target.decode("ascii")
        headers = {"Accept": f"{_JSON_CONTENT_TYPE}, {_PROBLEM_CONTENT_TYPE}"}
        values = {
            "@method": method,
            "@authority": self._profile.authority,
            "@path": path,
            "@query": "?" + query_text,
        }
        components = ["@method", "@authority", "@path", "@query"]
        if body is not None:
            digest = serialize_structured_field(
                {"sha-256": (sha256(body).digest(), {})}
            )
            headers["Content-Type"] = _JSON_CONTENT_TYPE
            headers["Content-Digest"] = digest
            values["content-type"] = _JSON_CONTENT_TYPE
            values["content-digest"] = digest
            components.extend(("content-type", "content-digest"))

        created = self._clock()
        if type(created) is not int or created < 0:
            raise TypeError(
                "clock must return a non-negative integer Unix timestamp"
            )
        nonce = self._nonce_source()
        if type(nonce) is not bytes or len(nonce) != 16:
            raise TypeError("nonce_source must return exactly 16 bytes")
        nonce_text = urlsafe_b64encode(nonce).rstrip(b"=").decode("ascii")
        parameters = {
            "created": created,
            "expires": created + _SIGNATURE_LIFETIME_SECONDS,
            "nonce": nonce_text,
            "keyid": self._profile.credential_ref,
            "tag": _SIGNATURE_TAG,
        }
        member = ([(component, {}) for component in components], parameters)
        signature_input = serialize_structured_field({_SIGNATURE_LABEL: member})
        signature_base = "\n".join(
            [f'"{component}": {values[component]}' for component in components]
            + [f'"@signature-params": {serialize_structured_field([member])}']
        ).encode("ascii")
        signature = self._profile.private_key.sign(signature_base)
        headers["Signature-Input"] = signature_input
        headers["Signature"] = serialize_structured_field(
            {_SIGNATURE_LABEL: (signature, {})}
        )
        request = httpx.Request(method, url, headers=headers, content=body)
        # Signing covers the exact request target and authority assembled above.
        # Reject target or authority canonicalization instead of sending
        # different bytes under a signature for the original values.
        if (
            request.url.raw_path != raw_target
            or _single_header(request.headers, "host") != self._profile.authority
        ):
            raise RuntimeError(
                "HTTP client rewrote the signed request target"
            )
        return request

    async def _send(
        self,
        request: httpx.Request,
        *,
        success_limit: int,
    ) -> tuple[int, httpx.Headers, bytes]:
        """Read and release one response within one aggregate I/O deadline.

        An interruption after response acquisition transfers release ownership
        to a retained cleanup task; callers never inherit a live response.
        """

        response: httpx.Response | None = None
        deadline = (
            asyncio.get_running_loop().time()
            + self._profile.http_io_timeout_seconds
        )
        try:
            async with asyncio.timeout_at(deadline):
                try:
                    response = await self._http_client.send(
                        request,
                        auth=None,
                        follow_redirects=False,
                        stream=True,
                    )
                except httpx.UnsupportedProtocol:
                    # UnsupportedProtocol is a TransportError, but it exposes
                    # broken local HTTP composition rather than retryable API
                    # unavailability or mutation uncertainty.
                    raise RuntimeError(
                        "HTTP client does not support the signed HTTPS request"
                    ) from None
                limit = (
                    success_limit
                    if response.status_code == 200
                    else _MAX_PROBLEM_BYTES
                )
                body = await _read_at_most(response, limit + 1)
                # A read response is not delivered until its stream releases
                # the pool connection under the same aggregate deadline.
                await response.aclose()
        except asyncio.CancelledError:
            if response is not None:
                # Cancellation releases the caller promptly. The retained task
                # still owns any acquired response until the delivery deadline.
                self._schedule_response_cleanup(response, deadline=deadline)
            raise
        except BaseException:
            if response is not None:
                cleanup = self._schedule_response_cleanup(
                    response,
                    deadline=deadline,
                )
                await asyncio.shield(cleanup)
            raise
        assert response is not None
        return response.status_code, response.headers, body

    async def join_response_cleanup(self) -> None:
        """Join retained response releases before the process exits.

        The composition root closes the injected HTTP client. This narrower
        seam only proves that every cleanup task retained by this adapter has
        reached a terminal state before the process exits.
        """

        while self._response_cleanup_tasks:
            await asyncio.gather(*tuple(self._response_cleanup_tasks))

    def _schedule_response_cleanup(
        self,
        response: httpx.Response,
        *,
        deadline: float,
    ) -> asyncio.Task[None]:
        cleanup = asyncio.create_task(
            best_effort_release_response(response, deadline=deadline),
            name="provider-response-cleanup",
        )
        self._response_cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._response_cleanup_tasks.discard)
        return cleanup


async def _read_at_most(response: httpx.Response, maximum_bytes: int) -> bytes:
    """Read through the caller's overflow sentinel without growing past it."""

    body = bytearray()
    remaining = maximum_bytes
    async for chunk in response.aiter_raw():
        if not chunk:
            continue
        if len(chunk) >= remaining:
            body.extend(chunk[:remaining])
            break
        body.extend(chunk)
        remaining -= len(chunk)
    return bytes(body)


def _has_valid_success_envelope(headers: httpx.Headers) -> bool:
    return not (
        _single_header(headers, "content-type") != _JSON_CONTENT_TYPE
        or headers.get_list("content-encoding")
    )


def _validated_problem(
    status: int,
    headers: httpx.Headers,
    body: bytes,
) -> _ValidatedProblem | None:
    """Return a complete recognized API problem and its bounded diagnostic.

    A malformed problem remains an unexpected response and cannot authorize a
    domain classification. The surrounding transport path still owns mutation
    certainty.
    """

    expected = _PROBLEM_PROFILES.get(status)
    if (
        expected is None
        or len(body) > _MAX_PROBLEM_BYTES
        or _single_header(headers, "content-type") != _PROBLEM_CONTENT_TYPE
        or headers.get_list("content-encoding")
    ):
        return None
    try:
        document = parse_canonical_json_bytes(body)
    except CanonicalJsonDecodeError:
        return None
    if type(document) is not dict:
        return None
    request_id = document.get("request_id")
    if (
        type(request_id) is not str
        or not _is_header_safe_request_id(request_id)
        or document.get("status") != status
        or document.get("type") != expected.problem_type
        or document.get("instance") != _api_request_instance(request_id)
        or _single_header(headers, "x-request-id") != request_id
    ):
        return None
    return _ValidatedProblem(
        profile=expected,
        diagnostic=_problem_diagnostic(document),
    )


def _problem_diagnostic(document: dict[str, object]) -> _ProblemDiagnostic | None:
    """Admit bounded API-authored text to the operator diagnostic event."""

    code = document.get("code")
    detail = document.get("detail")
    if (
        type(code) is not str
        or len(code) > 128
        or re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", code) is None
        or type(detail) is not str
        or not detail
        or len(detail.encode("utf-8")) > 1_024
    ):
        return None
    return _ProblemDiagnostic(code=code, detail=ApiDiagnosticText(detail))


def _observe_problem_response(
    status: int,
    headers: httpx.Headers,
    body: bytes,
    *,
    operation: str,
) -> _ValidatedProblem | None:
    """Log one non-success response and return any authoritative API problem.

    Logging and lifecycle classification share this parsed value so a malformed
    problem cannot appear authoritative in one path but not the other.
    """

    current = interpret_problem(
        operation=operation, status=status, body=body,
        content_type=(None if headers.get_list("content-encoding")
                      else _single_header(headers, "content-type")),
        header_request_id=_single_header(headers, "x-request-id"),
    )
    if current.supported:
        problem = (_ValidatedProblem(
            profile=_ProblemProfile(
                current.problem_type,
                _provider_protocol.ProviderProtocolFailureReason.AUTHORIZATION_DENIED,
            ), diagnostic=None,
        ) if current.verified else None)
    else:
        problem = _validated_problem(status, headers, body)
    _report_non_success_response(status, headers, operation=operation, problem=problem,
                                 current=current if current.supported else None)
    return problem


def _protocol_failure(
    problem: _ValidatedProblem | None,
    *,
    unexpected_certainty: _provider_protocol.ExecutionAttemptCommitCertainty,
) -> _provider_protocol.ProviderProtocolFailure:
    if problem is not None and problem.profile.failure_reason is not None:
        return _provider_protocol.ProviderProtocolFailure(
            problem.profile.failure_reason,
            _provider_protocol.ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
        )
    return _provider_protocol.ProviderProtocolFailure(
        _provider_protocol.ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
        unexpected_certainty,
    )


def _is_unavailable_response(
    status: int,
    problem: _ValidatedProblem | None,
) -> bool:
    return status in _UNAVAILABLE_RESPONSE_STATUSES or (
        status == _REQUEST_BODY_TIMEOUT_STATUS and problem is not None
    )


def _single_header(headers: httpx.Headers, name: str) -> str | None:
    values = headers.get_list(name)
    return values[0] if len(values) == 1 else None


def _is_header_safe_request_id(value: str) -> bool:
    if not value or len(value) > 128:
        return False
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError:
        return False
    return all(0x21 <= byte <= 0x7E for byte in encoded)


def _report_non_success_response(
    http_status: int,
    headers: httpx.Headers,
    *,
    operation: str,
    problem: _ValidatedProblem | None,
    current: FailureInterpretation | None = None,
) -> None:
    """Expose upstream diagnostics without changing the lifecycle outcome.

    The API and edge permit correlation values beyond the operator log's token
    alphabet. Their distinct reversible forms preserve ownership without
    narrowing either upstream contract or guessing which layer answered. API
    problem details are bounded client diagnostics and may quote request facts;
    they are eligible only for the provider-operator diagnostic event, never
    projection into another public response.
    """

    # Keep both records from this response on one policy snapshot. Reloading for
    # the diagnostic could split one observation across a concurrent policy change.
    event_logging = ProviderEventLogging.load()
    server_a_request_instance = None
    request_id = _single_header(headers, "x-request-id")
    if request_id is not None and _is_header_safe_request_id(request_id):
        server_a_request_instance = _api_request_instance(request_id)
    edge_request_id_percent_encoded = None
    edge_request_id = _single_header(headers, "nmr-edge-request-id")
    if edge_request_id is not None and _is_header_safe_request_id(edge_request_id):
        edge_request_id_percent_encoded = quote(edge_request_id, safe="")
    event_logging.emit(
        _events.ProviderEndpointNonSuccessResponse(
            http_status=http_status,
            server_a_request_instance=server_a_request_instance,
            edge_request_id_percent_encoded=edge_request_id_percent_encoded,
        )
    )
    if current is not None:
        event_logging.emit(_events.ProviderEndpointProblemDiagnostic(
            operation=operation,
            http_status=http_status,
            server_a_request_instance=server_a_request_instance,
            edge_request_id_percent_encoded=edge_request_id_percent_encoded,
            problem_code=current.code, problem_detail=current.detail,
            verified=current.verified, rejection=current.rejection,
            body_request_id=current.body_request_id,
        ))
    if problem is not None and problem.diagnostic is not None:
        api_problem_diagnostic = problem.diagnostic
        event_logging.emit(
            _events.ProviderEndpointProblemDiagnostic(
                operation=operation,
                http_status=http_status,
                server_a_request_instance=server_a_request_instance,
                edge_request_id_percent_encoded=edge_request_id_percent_encoded,
                problem_code=str(api_problem_diagnostic.code),
                problem_detail=str(api_problem_diagnostic.detail),
            )
        )


def _api_request_instance(request_id: str) -> str:
    return f"urn:nmr-api:request:{quote(request_id, safe='')}"


def _job_input_query(analysis_kind_ref: str) -> bytes:
    if not is_analysis_kind_ref(analysis_kind_ref):
        raise ValueError("analysis_kind_ref must be a bounded lower-snake key")
    encoded = analysis_kind_ref.encode("ascii")
    return _JOB_INPUT_QUERY_FIELD.encode("ascii") + b"=" + encoded


def _require_http_io_timeout(value: object) -> float:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or value <= 0
        or value >= _SIGNATURE_LIFETIME_SECONDS
    ):
        raise ValueError(
            "http_io_timeout_seconds must be positive and below the "
            f"{_SIGNATURE_LIFETIME_SECONDS}-second signature lifetime"
        )
    return float(value)


def _canonical_https_origin(value: object) -> tuple[str, str]:
    """Return the canonical URL origin and authority covered by signatures."""

    if type(value) is not str or not value or value != value.strip():
        raise ValueError("origin must be one canonical HTTPS origin")
    try:
        value.encode("ascii")
        parsed = urlsplit(value)
        port = parsed.port
    except (UnicodeError, ValueError):
        raise ValueError("origin must be one canonical HTTPS origin") from None
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.netloc.endswith(":")
        or "%" in host
        or any(ord(character) <= 0x20 or ord(character) == 0x7F for character in value)
    ):
        raise ValueError("origin must be one canonical HTTPS origin")
    try:
        parsed_ip = ip_address(host)
    except ValueError:
        if _HOST_RE.fullmatch(host) is None:
            raise ValueError("origin must be one canonical HTTPS origin") from None
        rendered_host = host.lower()
    else:
        rendered_host = (
            f"[{parsed_ip}]" if isinstance(parsed_ip, IPv6Address) else str(parsed_ip)
        )
    if port is not None and port <= 0:
        raise ValueError("origin must be one canonical HTTPS origin")
    authority = rendered_host
    if port is not None and port != 443:
        authority += f":{port}"
    return f"https://{authority}", authority
