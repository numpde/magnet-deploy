from __future__ import annotations

import asyncio
from base64 import urlsafe_b64encode
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email.utils import format_datetime
from hashlib import sha256
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx
from http_sf import parse as parse_structured_field

from magnet_provider.attempt_start import (
    MAX_ATTEMPT_START_RESPONSE_BYTES,
    prepare_attempt_start,
)
from magnet_provider.attempt_outcome import prepare_attempt_fail
from magnet_provider.attempt_progress import (
    AttemptProgressPhase,
    prepare_attempt_progress,
)
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryPage,
    ExecutionAttemptInventoryUnavailable,
)
from magnet_provider.provider_protocol import (
    ExecutionAttemptCommitCertainty,
    ExecutionAttemptConflict,
    ExecutionAttemptNotFound,
    ExecutionAttemptReadUnavailable,
    ExecutionAttemptUnavailable,
    JobInputReadUnavailable,
    ProviderJobNotFound,
    ProviderProtocolFailure,
    ProviderProtocolFailureReason,
)
from magnet_provider.job_feed import (
    JOBS_LIST_RESPONSE_SCHEMA_ID,
    MAX_JOB_FEED_RESPONSE_BYTES,
    JobFeedError,
    JobFeedPage,
    JobFeedUnavailable,
)
from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile
from magnet_provider.provider_hello import (
    PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
    ProviderHelloAnalysisOffering,
    ProviderHelloError,
    ProviderHelloRejected,
    ProviderHelloUnavailable,
    prepare_provider_hello,
)


_ORIGIN = "https://NMR.EXAMPLE:8443"
_AUTHORITY = "nmr.example:8443"
_CREDENTIAL_REF = "credential:provider:nmr-core"
_PRIVATE_KEY = Ed25519PrivateKey.generate()
_CLOCK = 1_700_000_000
_NONCE = b"0123456789abcdef"


class ProviderHttpSigningTests(unittest.IsolatedAsyncioTestCase):
    async def test_hello_posts_the_exact_signed_snapshot(self) -> None:
        captured: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _hello_response(request=request)

        command = _hello_command()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).publish_hello(command)

        self.assertEqual(outcome, datetime(2026, 7, 29, tzinfo=UTC))
        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.raw_path, b"/provider/v1/hello")
        self.assertEqual(await request.aread(), command.canonical_body)
        _assert_json_body_signature(self, request)

    async def test_feed_get_emits_exact_first_and_continuation_targets(self) -> None:
        captured: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _feed_response(
                request=request,
                analysis_kind_ref="mol_from_1h_peaks",
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            client = _client(http_client)
            first = await client.read_job_feed_page(
                analysis_kind_ref="mol_from_1h_peaks",
                has_provider_execution_attempt=False,
                limit=17,
                cursor=None,
            )
            continued = await client.read_job_feed_page(
                analysis_kind_ref="mol_from_1h_peaks",
                has_provider_execution_attempt=False,
                limit=17,
                cursor="opaque_-cursor",
            )

        self.assertIs(type(first), JobFeedPage)
        self.assertIs(type(continued), JobFeedPage)
        self.assertEqual(
            [request.url.raw_path for request in captured],
            [
                (
                    b"/provider/v1/jobs?analysis_kind_ref=mol_from_1h_peaks"
                    b"&has_provider_execution_attempt=false&limit=17"
                ),
                (
                    b"/provider/v1/jobs?analysis_kind_ref=mol_from_1h_peaks"
                    b"&has_provider_execution_attempt=false&limit=17"
                    b"&cursor=opaque_-cursor"
                ),
            ],
        )
        for request in captured:
            self.assertEqual(request.method, "GET")
            self.assertEqual(await request.aread(), b"")
            self.assertNotIn("content-digest", request.headers)

    async def test_attempt_inventory_get_emits_exact_fixed_view_target(self) -> None:
        captured: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _inventory_response(request=request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            client = _client(http_client)
            outcome = await client.read_execution_attempt_inventory_page(
                limit=1,
                cursor=None,
            )

        self.assertIs(type(outcome), ExecutionAttemptInventoryPage)
        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(
            request.url.raw_path,
            b"/provider/v1/execution-attempts?state=in_progress&limit=1",
        )
        self.assertEqual(await request.aread(), b"")
        self.assertNotIn("content-digest", request.headers)
        _assert_signature(
            self,
            request,
            components=("@method", "@authority", "@path", "@query"),
            values={
                "@method": "GET",
                "@authority": _AUTHORITY,
                "@path": "/provider/v1/execution-attempts",
                "@query": "?state=in_progress&limit=1",
            },
        )

    async def test_attempt_inventory_preserves_read_failure_meaning(self) -> None:
        cases = (
            (_unavailable_response(503), ExecutionAttemptInventoryUnavailable),
            (_problem_response(401), ProviderProtocolFailure),
        )
        for response, expected_type in cases:
            with self.subTest(status=response.status_code):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _request, response=response: response
                    ),
                    trust_env=False,
                ) as http_client:
                    client = _client(http_client)
                    outcome = await client.read_execution_attempt_inventory_page(
                        limit=1,
                        cursor=None,
                    )
                self.assertIs(type(outcome), expected_type)

    async def test_get_signs_and_sends_one_exact_target(self) -> None:
        captured: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _success_response(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            client = _client(http_client)
            outcome = await client.read_job_input(
                job_ref="job:alpha",
                analysis_kind_ref="mol_from_1h_peaks",
            )

        self.assertEqual(outcome, b'{"ok":true}')
        self.assertEqual(len(captured), 1)
        request = captured[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.headers.get_list("host"), [_AUTHORITY])
        self.assertEqual(
            request.url.raw_path,
            (
                b"/provider/v1/jobs/job:alpha/input"
                b"?analysis_kind_ref=mol_from_1h_peaks"
            ),
        )
        self.assertEqual(await request.aread(), b"")
        self.assertNotIn("content-type", request.headers)
        self.assertNotIn("content-digest", request.headers)
        _assert_signature(
            self,
            request,
            components=("@method", "@authority", "@path", "@query"),
            values={
                "@method": "GET",
                "@authority": _AUTHORITY,
                "@path": "/provider/v1/jobs/job:alpha/input",
                "@query": "?analysis_kind_ref=mol_from_1h_peaks",
            },
        )

    async def test_attempt_read_signs_the_verbatim_attempt_path(self) -> None:
        captured: list[httpx.Request] = []
        attempt_ref = "execution_attempt:sha256:" + "1" * 64

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _success_response(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).read_execution_attempt(
                attempt_ref
            )

        self.assertEqual(outcome, b'{"ok":true}')
        self.assertEqual(len(captured), 1)
        request = captured[0]
        expected_path = f"/provider/v1/execution-attempts/{attempt_ref}"
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.raw_path, expected_path.encode("ascii"))
        self.assertEqual(await request.aread(), b"")
        self.assertNotIn("content-digest", request.headers)
        _assert_signature(
            self,
            request,
            components=("@method", "@authority", "@path", "@query"),
            values={
                "@method": "GET",
                "@authority": _AUTHORITY,
                "@path": expected_path,
                "@query": "?",
            },
        )

    async def test_attempt_read_preserves_read_failure_meaning(self) -> None:
        attempt_ref = "execution_attempt:sha256:" + "1" * 64
        cases = (
            (_problem_response(404), ExecutionAttemptNotFound()),
            *(
                (_unavailable_response(status), ExecutionAttemptReadUnavailable())
                for status in (500, 502, 503, 504)
            ),
        )
        for response, expected in cases:
            with self.subTest(status=response.status_code):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _request, response=response: response
                    ),
                    trust_env=False,
                ) as http_client:
                    outcome = await _client(http_client).read_execution_attempt(
                        attempt_ref
                    )
                self.assertEqual(outcome, expected)

    async def test_post_reuses_command_bytes_but_refreshes_signature(self) -> None:
        captured: list[httpx.Request] = []
        nonces = iter((b"0123456789abcdef", b"fedcba9876543210"))

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _success_response(request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            client = _client(http_client, nonce_source=lambda: next(nonces))
            command = prepare_attempt_start(
                job_ref="job:alpha",
                provider_ref="provider:nmr-core",
                provider_attempt_key="attempt-alpha",
            )
            first = await client.start_attempt(command)
            second = await client.start_attempt(command)

        self.assertEqual(first, b'{"ok":true}')
        self.assertEqual(second, first)
        self.assertEqual([await request.aread() for request in captured], [
            command.canonical_body,
            command.canonical_body,
        ])
        self.assertNotEqual(
            captured[0].headers["signature-input"],
            captured[1].headers["signature-input"],
        )
        request = captured[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.raw_path, b"/provider/v1/execution-attempts/start")
        self.assertEqual(request.headers["content-type"], "application/json")
        _assert_json_body_signature(self, request)

    async def test_progress_put_signs_the_path_identity_and_exact_body(self) -> None:
        captured: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return _success_response(request)

        command = prepare_attempt_progress(
            execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
            phase=AttemptProgressPhase.RUNNING,
            condition_code="interpreter_deadline_exceeded",
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).report_attempt_progress(command)

        self.assertEqual(outcome, b'{"ok":true}')
        request = captured[0]
        self.assertEqual(request.method, "PUT")
        self.assertEqual(
            request.url.raw_path,
            (
                b"/provider/v1/execution-attempts/"
                b"execution_attempt:sha256:"
                + b"0" * 64
                + b"/progress"
            ),
        )
        self.assertEqual(await request.aread(), command.canonical_body)
        _assert_json_body_signature(self, request, nonce=_NONCE)

    async def test_concurrent_progress_requests_keep_independent_signatures(
        self,
    ) -> None:
        commands = tuple(
            prepare_attempt_progress(
                execution_attempt_ref="execution_attempt:sha256:" + digit * 64,
                phase=AttemptProgressPhase.RUNNING,
                condition_code=None,
            )
            for digit in ("1", "2")
        )
        nonces = (b"0123456789abcdef", b"fedcba9876543210")
        nonce_source = iter(nonces)
        barrier = _TwoRequestBarrier()

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(barrier), trust_env=False
        ) as http_client:
            client = _client(http_client, nonce_source=lambda: next(nonce_source))
            async with asyncio.TaskGroup() as group:
                tasks = tuple(
                    group.create_task(client.report_attempt_progress(command))
                    for command in commands
                )
                await barrier.wait_until_full()
                barrier.release()

        self.assertEqual(
            tuple(task.result() for task in tasks),
            (b'{"ok":true}',) * 2,
        )
        self.assertEqual(
            len({request.headers["signature"] for request in barrier.requests}), 2
        )
        expected_requests = {
            f"/provider/v1/execution-attempts/"
            f"{command.execution_attempt_ref}/progress": command
            for command in commands
        }
        nonce_by_text = {
            urlsafe_b64encode(nonce).rstrip(b"=").decode("ascii"): nonce
            for nonce in nonces
        }
        self.assertEqual(
            {_signature_nonce(request) for request in barrier.requests},
            set(nonce_by_text),
        )
        for request in barrier.requests:
            command = expected_requests[request.url.path]
            self.assertEqual(await request.aread(), command.canonical_body)
            _assert_json_body_signature(
                self, request, nonce=nonce_by_text[_signature_nonce(request)]
            )

    async def test_post_routes_bind_exact_command_before_signing(self) -> None:
        def reject_signing() -> bytes:
            raise AssertionError("wrong-route command reached signing")

        async def reject_delivery(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("wrong-route command reached HTTP delivery")

        start_command = _start_command()
        fail_command = prepare_attempt_fail(
            execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
            failure_code="model_unavailable",
            failure_message="model unavailable",
        )
        cases = (
            (
                "publish_hello",
                start_command,
                "command must be an exact PreparedProviderHello",
            ),
            (
                "start_attempt",
                fail_command,
                "command must be an exact PreparedAttemptStart",
            ),
            (
                "complete_attempt",
                start_command,
                "command must be an exact PreparedAttemptComplete",
            ),
            (
                "fail_attempt",
                start_command,
                "command must be an exact PreparedAttemptFail",
            ),
            (
                "report_attempt_progress",
                start_command,
                "command must be an exact PreparedAttemptProgress",
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(reject_delivery),
            trust_env=False,
        ) as http_client:
            client = _client(http_client, nonce_source=reject_signing)
            for method_name, command, message in cases:
                with self.subTest(method=method_name):
                    with self.assertRaisesRegex(TypeError, f"^{message}$"):
                        await getattr(client, method_name)(command)


class ProviderHttpProfileTests(unittest.TestCase):
    def test_rejects_invalid_signed_channel_identity(self) -> None:
        invalid_fields = (
            ("origin", "http://nmr.example"),
            ("credential_ref", "bad"),
        )
        for field, value in invalid_fields:
            with self.subTest(field=field), self.assertRaises(ValueError):
                _profile(**{field: value})

    def test_rejects_wrong_private_key(self) -> None:
        with self.assertRaisesRegex(TypeError, "private_key must be an Ed25519"):
            _profile(private_key=object())

    def test_rejects_timeout_outside_signature_lifetime(self) -> None:
        with self.assertRaisesRegex(ValueError, "below the 300-second"):
            _profile(http_io_timeout_seconds=300)

    def test_redacts_private_key_from_repr(self) -> None:
        rendered = repr(_profile())
        self.assertNotIn("private_key", rendered)
        self.assertNotIn(repr(_PRIVATE_KEY), rendered)


class ProviderHttpOutcomeTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_verified_not_found_hello_rejection_is_isolated(self) -> None:
        with self.assertRaises(ProviderHelloRejected):
            await _hello_with_response(_problem_response(404))
        cases = (
            _problem_response(400),
            _problem_response(401),
            _problem_response(403),
            _problem_response(404, request_id_header="request:other"),
            _problem_response(404, document_updates={"code": "unknown"}),
        )
        for response in cases:
            with self.subTest(status=response.status_code):
                with self.assertRaises(ProviderHelloError) as raised:
                    await _hello_with_response(response)
                self.assertNotIsInstance(raised.exception, ProviderHelloRejected)

    async def test_hello_separates_unavailability_from_rejection(self) -> None:
        cases = (
            (_problem_response(408), ProviderHelloUnavailable()),
            (_unavailable_response(503), ProviderHelloUnavailable()),
        )
        for response, expected in cases:
            with self.subTest(status=response.status_code):
                self.assertEqual(await _hello_with_response(response), expected)
        with self.assertRaisesRegex(ProviderHelloError, "request_rejected"):
            await _hello_with_response(_problem_response(400))
        with self.assertRaisesRegex(ProviderHelloError, "unexpected_response"):
            await _hello_with_response(
                _problem_response(408, request_id_header="request:other")
            )

    async def test_feed_maps_authoritative_failures_and_unavailability(self) -> None:
        cases = (
            (
                _problem_response(401),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
            ),
            (
                _problem_response(404),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
            ),
            (_problem_response(408), JobFeedUnavailable()),
            (
                httpx.Response(401, stream=_BytesStream((b"{}",))),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
            ),
            *(
                (_unavailable_response(status), JobFeedUnavailable())
                for status in (429, 500, 502, 503, 504)
            ),
        )
        for response, expected in cases:
            with self.subTest(status=response.status_code):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _request, response=response: response
                    ),
                    trust_env=False,
                ) as http_client:
                    outcome = await _client(http_client).read_job_feed_page(
                        analysis_kind_ref="mol_from_1h_peaks",
                        has_provider_execution_attempt=False,
                        limit=1,
                        cursor=None,
                    )
                self.assertEqual(outcome, expected)

    async def test_feed_preserves_supported_retry_after_without_changing_mutation_policy(self) -> None:
        cases = (
            ("120", 120.0),
            (format_datetime(datetime.fromtimestamp(_CLOCK + 90, UTC), usegmt=True), 90.0),
            ("0", None), ("-1", None), ("nan", None), ("9" * 400, None),
            (format_datetime(datetime.fromtimestamp(_CLOCK - 10, UTC), usegmt=True), None),
        )
        for status in (429, 503):
            for value, expected in cases:
                with self.subTest(status=status, value=value):
                    response = _unavailable_response(status)
                    response.headers["retry-after"] = value
                    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: response), trust_env=False) as http_client:
                        result = await _client(http_client).read_job_feed_page(
                            analysis_kind_ref="mol_from_1h_peaks", has_provider_execution_attempt=False, limit=1, cursor=None,
                        )
                    self.assertEqual(result, JobFeedUnavailable(retry_after_seconds=expected))
        mutation = await _start_with_response(_unavailable_response(429))
        self.assertIs(type(mutation), ProviderProtocolFailure)
        self.assertIs(mutation.commit_certainty, ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE)

    async def test_feed_invalid_success_envelope_is_protocol_failure(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "text/plain"},
                    stream=_BytesStream((_feed_body(),)),
                )
            ),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).read_job_feed_page(
                analysis_kind_ref="mol_from_1h_peaks",
                has_provider_execution_attempt=False,
                limit=1,
                cursor=None,
            )
        self.assertEqual(
            outcome,
            ProviderProtocolFailure(
                ProviderProtocolFailureReason.INVALID_SUCCESS_ENVELOPE,
                ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
            ),
        )

    async def test_feed_success_body_is_bounded_before_parsing(self) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_BytesStream(
                    (b"x" * MAX_JOB_FEED_RESPONSE_BYTES, b"overflow")
                ),
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            with self.assertRaises(JobFeedError) as caught:
                await _client(http_client).read_job_feed_page(
                    analysis_kind_ref="mol_from_1h_peaks",
                    has_provider_execution_attempt=False,
                    limit=1,
                    cursor=None,
                )
        self.assertEqual(caught.exception.reason, "response_too_large")

    async def test_mutation_maps_problem_facts_and_unavailability(self) -> None:
        cases = (
            (_problem_response(404), ProviderJobNotFound()),
            (_problem_response(409), ExecutionAttemptConflict()),
            (
                _problem_response(408),
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED
                ),
            ),
            (
                _problem_response(408, request_id_header="request:other"),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                ),
            ),
            *(
                (
                    _unavailable_response(status),
                    ExecutionAttemptUnavailable(
                        ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                    ),
                )
                for status in (500, 502, 503, 504)
            ),
            (
                _problem_response(404, request_id_header="request:other"),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                ),
            ),
            (
                httpx.Response(409, stream=_BytesStream((b"{}",))),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                ),
            ),
        )
        for response, expected in cases:
            with self.subTest(
                status=response.status_code,
                expected=type(expected).__name__,
            ):
                outcome = await _start_with_response(response)
                self.assertEqual(outcome, expected)

    async def test_non_success_response_retains_safe_request_correlation(
        self,
    ) -> None:
        cases = (
            (
                503,
                "x-request-id",
                "request:odd/=?&",
                (
                    "provider_event='provider_endpoint_non_success_response'",
                    "http_status=503",
                    "server_a_request_instance="
                    "'urn:nmr-api:request:request%3Aodd%2F%3D%3F%26'",
                ),
            ),
            (
                502,
                "nmr-edge-request-id",
                "edge-request:odd/=?&",
                (
                    "provider_event='provider_endpoint_non_success_response'",
                    "http_status=502",
                    "edge_request_id_percent_encoded="
                    "'edge-request%3Aodd%2F%3D%3F%26'",
                ),
            ),
            (
                503,
                "x-request-id",
                "request id with spaces",
                (
                    "provider_event='provider_endpoint_non_success_response'",
                    "http_status=503",
                ),
            ),
        )
        for status, header_name, request_id, expected_facts in cases:
            with self.subTest(request_id=request_id):
                response = httpx.Response(
                    status,
                    headers={header_name: request_id},
                    stream=_BytesStream((b"unavailable",)),
                )
                with self.assertLogs(
                    "magnet_provider.provider_event_logging", level="INFO"
                ) as logs:
                    outcome = await _start_with_response(response)

                self.assertEqual(
                    outcome,
                    ExecutionAttemptUnavailable(
                        ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                    ),
                )
                self.assertEqual(len(logs.records), 1)
                message = logs.records[0].getMessage()
                for fact in expected_facts:
                    self.assertIn(fact, message)

    async def test_non_success_response_reports_api_diagnostic_separately(
        self,
    ) -> None:
        with self.assertLogs(
            "magnet_provider.provider_event_logging", level="DEBUG"
        ) as logs:
            await _start_with_response(_problem_response(400))

        self.assertEqual(
            [record.levelname for record in logs.records],
            ["INFO", "DEBUG"],
        )
        response_message, diagnostic_message = (
            record.getMessage() for record in logs.records
        )
        shared_facts = (
            "http_status=400",
            "server_a_request_instance='urn:nmr-api:request:request%3Atest'",
        )
        for message in (response_message, diagnostic_message):
            for fact in shared_facts:
                self.assertIn(fact, message)
        self.assertIn(
            "provider_event='provider_endpoint_non_success_response'",
            response_message,
        )
        for fact in (
            "provider_event='provider_endpoint_problem_diagnostic'",
            "api_problem_diagnostic.code='provider_request_invalid'",
            "api_problem_diagnostic.detail='The signed request was rejected.'",
        ):
            self.assertIn(fact, diagnostic_message)

    async def test_current_authorization_diagnostic_is_retained_without_false_certainty(self) -> None:
        for header, updates, verified in (
            ("request:test", {}, True),
            ("request:other", {}, False),
            ("request:test", {"instance": "urn:nmr-api:request:other"}, False),
            ("request:test", {"code": "old_code"}, False),
        ):
            with self.subTest(header=header, updates=updates):
                with self.assertLogs(
                    "magnet_provider.provider_event_logging", level="DEBUG"
                ) as logs:
                    outcome = await _start_with_response(_problem_response(
                        403, request_id_header=header, document_updates=updates,
                    ))
                self.assertEqual(outcome, ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHORIZATION_DENIED if verified
                    else ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                ))
                message = "\n".join(record.getMessage() for record in logs.records)
                self.assertIn("Check the provider account permissions.", message)
                self.assertIn("operation='execution_attempt_start'", message)
                self.assertIn("request:test", message)
                self.assertIn("api_problem_diagnostic.verified=" + str(verified), message)
                if not verified:
                    self.assertIn("api_problem_diagnostic.rejection=", message)

    async def test_current_same_503_causes_reach_operator_diagnostics(self) -> None:
        # These current API documents share status, but disclose different facts.
        for updates in (
            {"code": "provider_execution_attempt_capacity_exhausted",
             "detail": "The provider has reached its active Attempt limit."},
            {"type": "urn:nmr-api:problem:mutation-outcome-unconfirmed",
             "title": "Change outcome unconfirmed", "code": "service_unavailable",
             "detail": "The operation may have changed state; its outcome is unconfirmed."},
            {"code": "database_work_slots_exhausted",
             "detail": "The database cannot accept this step; earlier effects are not confirmed."},
        ):
            with self.subTest(code=updates["code"], kind=updates.get("type")):
                with self.assertLogs(
                    "magnet_provider.provider_event_logging", level="DEBUG"
                ) as logs:
                    await _start_with_response(_problem_response(503, document_updates=updates))
                message = "\n".join(record.getMessage() for record in logs.records)
                self.assertIn("operation='execution_attempt_start'", message)
                self.assertIn("api_problem_diagnostic.verified=True", message)
                self.assertIn(updates["code"], message)
                self.assertIn(updates["detail"], message)
                self.assertIn(updates.get("type", "urn:nmr-api:problem:service-unavailable"), message)
                self.assertIn("api_problem_diagnostic.recovery_mode='same_start'", message)
                self.assertIn("api_problem_diagnostic.recovery_description=", message)
                effect = {"provider_execution_attempt_capacity_exhausted": "no_domain_change",
                          "service_unavailable": "unconfirmed",
                          "database_work_slots_exhausted": "no_assertion"}[updates["code"]]
                self.assertIn("api_problem_diagnostic.current_send_effect='" + effect + "'", message)

    async def test_current_same_503_uses_declared_send_effects(self) -> None:
        for updates, certainty in (
            ({"code": "provider_execution_attempt_capacity_exhausted",
              "detail": "The provider has reached its active Attempt limit."},
             ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED),
            ({"type": "urn:nmr-api:problem:mutation-outcome-unconfirmed",
              "title": "Change outcome unconfirmed", "code": "service_unavailable",
              "detail": "The operation may have changed state; its outcome is unconfirmed."},
             ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),
            ({"code": "database_work_slots_exhausted",
              "detail": "The database cannot accept this step; earlier effects are not confirmed."},
             ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),
        ):
            with self.subTest(code=updates["code"], kind=updates.get("type")):
                outcome = await _start_with_response(_problem_response(503, document_updates=updates))
                self.assertEqual(outcome, ExecutionAttemptUnavailable(certainty))

    async def test_uncorrelated_capacity_refusal_cannot_prove_no_change(self) -> None:
        with self.assertLogs("magnet_provider.provider_event_logging", level="DEBUG") as logs:
            outcome = await _start_with_response(_problem_response(
                503, request_id_header="request:other", document_updates={
                    "code": "provider_execution_attempt_capacity_exhausted",
                    "detail": "The provider has reached its active Attempt limit.",
                },
            ))
        self.assertEqual(outcome, ExecutionAttemptUnavailable(
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
        ))
        message = "\n".join(record.getMessage() for record in logs.records)
        self.assertIn("api_problem_diagnostic.verified=False", message)
        self.assertNotIn("api_problem_diagnostic.current_send_effect=", message)
        self.assertNotIn("api_problem_diagnostic.recovery_mode=", message)

    async def test_current_rejection_reason_and_send_effect_are_independent(self) -> None:
        for status, updates, reason, certainty in (
            (400, {"code": "provider_request_invalid"}, ProviderProtocolFailureReason.BAD_REQUEST,
             ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),
            (401, {"code": "authentication_failed", "detail": "Request authentication failed."},
             ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
             ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED),
            (403, {}, ProviderProtocolFailureReason.AUTHORIZATION_DENIED,
             ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),
        ):
            with self.subTest(status=status):
                outcome = await _start_with_response(_problem_response(status, document_updates=updates))
                self.assertEqual(outcome, ProviderProtocolFailure(reason, certainty))

    async def test_current_malformed_domain_problem_cannot_classify_attempt(self) -> None:
        for status, code in ((404, "resource_not_found"), (409, "operation_conflict")):
            for malformed in ({"code": None}, {"detail": None}, {"unexpected_extension": "untrusted"}):
                with self.subTest(status=status, malformed=malformed):
                    updates = {"code": code, "detail": "The requested operation was rejected.", **malformed}
                    outcome = await _start_with_response(_problem_response(status, document_updates=updates))
                    self.assertEqual(outcome, ProviderProtocolFailure(
                        ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
                        ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                    ))

    async def test_legacy_authorization_without_current_diagnostics_is_unverified(self) -> None:
        outcome = await _start_with_response(_problem_response(
            403, document_updates={"code": None, "detail": None},
        ))
        self.assertEqual(outcome, ProviderProtocolFailure(
            ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
        ))

    async def test_unrecognized_problem_presentation_cannot_authorize_lifecycle(self) -> None:
        response = _problem_response(
            404,
            document_updates={
                "title": "Changed presentation",
                "presentation_extension": "ignored",
            },
        )

        self.assertEqual(await _start_with_response(response), ProviderProtocolFailure(
            ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
        ))

    async def test_unusable_diagnostic_remains_unverified_operator_evidence(self) -> None:
        response = _problem_response(400, document_updates={"detail": ""})
        with self.assertLogs(
            "magnet_provider.provider_event_logging", level="DEBUG"
        ) as logs:
            outcome = await _start_with_response(response)
        self.assertEqual(outcome, ProviderProtocolFailure(
            ProviderProtocolFailureReason.UNEXPECTED_RESPONSE,
            ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
        ))
        message = "\n".join(record.getMessage() for record in logs.records)
        self.assertIn("api_problem_diagnostic.verified=False", message)
        self.assertIn("api_problem_diagnostic.rejection='invalid_diagnostic'", message)
        self.assertNotIn("api_problem_diagnostic.current_send_effect=", message)

    async def test_read_maps_authoritative_and_unavailable_statuses(self) -> None:
        cases = (
            (
                _problem_response(401),
                ProviderProtocolFailure(
                    ProviderProtocolFailureReason.AUTHENTICATION_FAILED,
                    ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED,
                ),
            ),
            (_problem_response(404), ProviderJobNotFound()),
            (_problem_response(408), JobInputReadUnavailable()),
            *(
                (_unavailable_response(status), JobInputReadUnavailable())
                for status in (500, 502, 503, 504)
            ),
        )
        for response, expected in cases:
            with self.subTest(status=response.status_code):
                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda _request, response=response: response
                    ),
                    trust_env=False,
                ) as http_client:
                    outcome = await _client(http_client).read_job_input(
                        job_ref="job:missing",
                        analysis_kind_ref="mol_from_1h_peaks",
                    )
                self.assertEqual(outcome, expected)

    async def test_terminal_not_found_uses_attempt_route_context(self) -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: _problem_response(404)),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).fail_attempt(
                prepare_attempt_fail(
                    execution_attempt_ref="execution_attempt:sha256:" + "0" * 64,
                    failure_code="model_unavailable",
                    failure_message="model unavailable",
                )
            )
        self.assertIs(type(outcome), ExecutionAttemptNotFound)

    async def test_invalid_success_envelope_is_protocol_failure(self) -> None:
        response = httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            stream=_BytesStream((b'{}',)),
        )
        outcome = await _start_with_response(response)
        self.assertEqual(
            outcome,
            ProviderProtocolFailure(
                ProviderProtocolFailureReason.INVALID_SUCCESS_ENVELOPE,
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
            ),
        )

    async def test_verified_rejection_preserves_its_declared_send_certainty(
        self,
    ) -> None:
        for status, reason in (
            (400, ProviderProtocolFailureReason.BAD_REQUEST),
            (401, ProviderProtocolFailureReason.AUTHENTICATION_FAILED),
            (403, ProviderProtocolFailureReason.AUTHORIZATION_DENIED),
            (413, ProviderProtocolFailureReason.BAD_REQUEST),
            (414, ProviderProtocolFailureReason.BAD_REQUEST),
            (431, ProviderProtocolFailureReason.BAD_REQUEST),
        ):
            with self.subTest(status=status):
                outcome = await _start_with_response(_problem_response(status))
                self.assertEqual(
                    outcome,
                    ProviderProtocolFailure(
                        reason,
                        ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED if status == 401
                        else ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE,
                    ),
                )

    async def test_transport_certainty_distinguishes_connect_from_read_failure(
        self,
    ) -> None:
        for error_type, expected in (
            (httpx.ConnectError, ExecutionAttemptCommitCertainty.PROVEN_NOT_COMMITTED),
            (httpx.ReadError, ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),
            (httpx.LocalProtocolError, ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE),
        ):
            with self.subTest(error=error_type.__name__):
                async def handler(request: httpx.Request) -> httpx.Response:
                    raise error_type("transport failed", request=request)

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler),
                    trust_env=False,
                ) as http_client:
                    outcome = await _client(http_client).start_attempt(_start_command())
                self.assertEqual(
                    outcome,
                    ExecutionAttemptUnavailable(expected),
                )

    async def test_unsupported_transport_is_local_composition_failure(
        self,
    ) -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.UnsupportedProtocol(
                "transport does not support signed HTTPS",
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            with self.assertRaisesRegex(
                RuntimeError,
                "HTTP client does not support the signed HTTPS request",
            ):
                await _client(http_client).start_attempt(_start_command())

    async def test_success_body_is_bounded_for_the_existing_parser(self) -> None:
        maximum = MAX_ATTEMPT_START_RESPONSE_BYTES

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_BytesStream((b"x" * maximum, b"overflow")),
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).start_attempt(_start_command())

        self.assertIs(type(outcome), bytes)
        self.assertEqual(len(outcome), maximum + 1)

    async def test_rejects_untransportable_analysis_kind_locally(self) -> None:
        async def reject_delivery(_request: httpx.Request) -> httpx.Response:
            raise AssertionError("invalid query reached HTTP delivery")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(reject_delivery),
            trust_env=False,
        ) as http_client:
            for value in ("é" * 100, " private "):
                with self.subTest(value_type=type(value).__name__):
                    with self.assertRaisesRegex(
                        ValueError,
                        "bounded lower-snake key",
                    ):
                        await _client(http_client).read_job_input(
                            job_ref="job:alpha",
                            analysis_kind_ref=value,
                        )

    async def test_http_io_timeout_bounds_request_send(self) -> None:
        async def handler(_request: httpx.Request) -> httpx.Response:
            await asyncio.Future()
            raise AssertionError("unreachable")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            outcome = await _client(
                http_client,
                http_io_timeout_seconds=0.01,
            ).start_attempt(_start_command())

        self.assertEqual(
            outcome,
            ExecutionAttemptUnavailable(
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
        )

    async def test_http_io_timeout_bounds_response_close(self) -> None:
        response = httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_HangingCloseStream((b'{}',)),
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: response),
            trust_env=False,
        ) as http_client:
            outcome = await _client(
                http_client,
                http_io_timeout_seconds=0.01,
            ).start_attempt(_start_command())

        self.assertEqual(
            outcome,
            ExecutionAttemptUnavailable(
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
        )

    async def test_oversized_response_cleanup_retries_the_raw_stream(self) -> None:
        stream = _HangingCloseStream((b"x" * 1_000_000,))
        response = httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=stream,
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: response),
            trust_env=False,
        ) as http_client:
            client = _client(http_client, http_io_timeout_seconds=0.01)
            outcome = await asyncio.wait_for(
                client.start_attempt(_start_command()),
                timeout=0.2,
            )
            await asyncio.wait_for(client.join_response_cleanup(), timeout=0.2)

        self.assertEqual(
            outcome,
            ExecutionAttemptUnavailable(
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
        )
        self.assertEqual(stream.close_calls, 2)
        self.assertTrue(stream.second_close_finished.is_set())

    async def test_read_timeout_cannot_hang_in_response_close(self) -> None:
        response = httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_HangingReadAndCloseStream(),
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: response),
            trust_env=False,
        ) as http_client:
            outcome = await asyncio.wait_for(
                _client(
                    http_client,
                    http_io_timeout_seconds=0.01,
                ).start_attempt(_start_command()),
                timeout=0.2,
            )

        self.assertEqual(
            outcome,
            ExecutionAttemptUnavailable(
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
        )

    async def test_close_error_cannot_replace_primary_read_failure(self) -> None:
        response = httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_FailingReadAndCloseStream(),
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _request: response),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).start_attempt(_start_command())

        self.assertEqual(
            outcome,
            ExecutionAttemptUnavailable(
                ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
            ),
        )

    async def test_concurrent_cancellations_join_every_response_cleanup(
        self,
    ) -> None:
        for first_release in (0, 1):
            with self.subTest(first_release=first_release):
                await _prove_cleanup_pair_retained(self, first_release)

    async def test_read_transport_failure_is_unavailable(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("read failed", request=request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            outcome = await _client(http_client).read_job_input(
                job_ref="job:alpha",
                analysis_kind_ref="mol_from_1h_peaks",
            )
        self.assertIs(type(outcome), JobInputReadUnavailable)

    async def test_shared_http_close_interrupts_every_active_operation(
        self,
    ) -> None:
        transport = _CloseInterruptTransport()
        async with httpx.AsyncClient(
            transport=transport, trust_env=False
        ) as http_client:
            client = _client(http_client)
            async with asyncio.TaskGroup() as group:
                read = group.create_task(
                    client.read_job_input(
                        job_ref="job:alpha",
                        analysis_kind_ref="mol_from_1h_peaks",
                    )
                )
                mutation = group.create_task(
                    client.start_attempt(_start_command())
                )
                await transport.wait_until_full()
                await http_client.aclose()

            self.assertIs(type(read.result()), JobInputReadUnavailable)
            self.assertEqual(
                mutation.result(),
                ExecutionAttemptUnavailable(
                    ExecutionAttemptCommitCertainty.COMMIT_POSSIBLE
                ),
            )
            with self.assertRaisesRegex(RuntimeError, "client has been closed"):
                await client.read_job_input(
                    job_ref="job:later",
                    analysis_kind_ref="mol_from_1h_peaks",
                )
        self.assertEqual(transport.request_count, 2)

class _BytesStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _TwoRequestBarrier:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self._full = asyncio.Event()
        self._release = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) == 2:
            self._full.set()
        await self._release.wait()
        return _success_response(request)

    async def wait_until_full(self) -> None:
        await asyncio.wait_for(self._full.wait(), timeout=0.2)

    def release(self) -> None:
        self._release.set()


class _CloseInterruptTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.request_count = 0
        self._full = asyncio.Event()
        self._closed = asyncio.Event()

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        self.request_count += 1
        if self.request_count == 2:
            self._full.set()
        await self._closed.wait()
        raise httpx.ReadError("shared HTTP client closed", request=request)

    async def aclose(self) -> None:
        self._closed.set()

    async def wait_until_full(self) -> None:
        await asyncio.wait_for(self._full.wait(), timeout=0.2)


class _HangingCloseStream(_BytesStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        super().__init__(chunks)
        self.close_calls = 0
        self.first_close_started = asyncio.Event()
        self.second_close_started = asyncio.Event()
        self.second_close_finished = asyncio.Event()

    async def aclose(self) -> None:
        self.close_calls += 1
        close_call = self.close_calls
        if close_call == 1:
            self.first_close_started.set()
        elif close_call == 2:
            self.second_close_started.set()
        try:
            await asyncio.Future()
        finally:
            if close_call == 2:
                self.second_close_finished.set()


async def _wait_for_events(events: tuple[asyncio.Event, ...]) -> None:
    await asyncio.wait_for(
        asyncio.gather(*(event.wait() for event in events)),
        timeout=0.2,
    )


async def _cancel_and_join(
    tasks: tuple[asyncio.Task[object], ...],
) -> list[object]:
    for task in tasks:
        if not task.done():
            task.cancel()
    return await asyncio.wait_for(
        asyncio.gather(*tasks, return_exceptions=True),
        timeout=0.2,
    )


class _HangingReadAndCloseStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.read_started = asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.read_started.set()
        await asyncio.Future()
        yield b"unreachable"

    async def aclose(self) -> None:
        await asyncio.Future()


class _ControlledCleanupStream(_BytesStream):
    def __init__(self) -> None:
        super().__init__((b'{}',))
        self.close_calls = 0
        self.first_close_started = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.cleanup_release = asyncio.Event()
        self.cleanup_finished = asyncio.Event()

    async def aclose(self) -> None:
        self.close_calls += 1
        if self.close_calls == 1:
            self.first_close_started.set()
            await asyncio.Future()
        if self.close_calls != 2:
            raise AssertionError("unexpected response close count")
        self.cleanup_started.set()
        await self.cleanup_release.wait()
        self.cleanup_finished.set()


async def _prove_cleanup_pair_retained(
    case: unittest.TestCase,
    first_release: int,
) -> None:
    streams = (_ControlledCleanupStream(), _ControlledCleanupStream())
    responses = iter(_cleanup_response(stream) for stream in streams)
    join: asyncio.Task[None] | None = None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: next(responses)),
        trust_env=False,
    ) as http_client:
        client = _client(http_client, http_io_timeout_seconds=1)
        deliveries = tuple(
            asyncio.create_task(client.start_attempt(_start_command()))
            for _ in streams
        )
        try:
            await _wait_for_events(tuple(item.first_close_started for item in streams))
            cancelled = await _cancel_and_join(deliveries)
            case.assertTrue(
                all(isinstance(item, asyncio.CancelledError) for item in cancelled)
            )
            await _wait_for_events(tuple(item.cleanup_started for item in streams))

            join = asyncio.create_task(client.join_response_cleanup())
            streams[first_release].cleanup_release.set()
            await _wait_for_events((streams[first_release].cleanup_finished,))
            done, _ = await asyncio.wait((join,), timeout=0.01)
            case.assertEqual(done, set())

            streams[1 - first_release].cleanup_release.set()
            await asyncio.wait_for(join, timeout=0.2)
            case.assertEqual([item.close_calls for item in streams], [2, 2])
        finally:
            for stream in streams:
                stream.cleanup_release.set()
            await _cancel_and_join(deliveries)
            cleanup_join = client.join_response_cleanup() if join is None else join
            await asyncio.wait_for(cleanup_join, timeout=0.2)


def _cleanup_response(stream: httpx.AsyncByteStream) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=stream,
    )


class _FailingReadAndCloseStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        raise httpx.ReadError("read failed")
        yield b"unreachable"

    async def aclose(self) -> None:
        raise RuntimeError("close failed")


def _client(
    http_client: httpx.AsyncClient,
    *,
    http_io_timeout_seconds: float = 1,
    nonce_source=lambda: _NONCE,
) -> ProviderHttpClient:
    return ProviderHttpClient(
        http_client=http_client,
        profile=_profile(http_io_timeout_seconds=http_io_timeout_seconds),
        clock=lambda: _CLOCK,
        nonce_source=nonce_source,
    )


def _profile(
    *,
    origin: object = _ORIGIN,
    credential_ref: object = _CREDENTIAL_REF,
    private_key: object = _PRIVATE_KEY,
    http_io_timeout_seconds: object = 1,
) -> ProviderHttpProfile:
    return ProviderHttpProfile(
        origin=origin,
        credential_ref=credential_ref,
        private_key=private_key,
        http_io_timeout_seconds=http_io_timeout_seconds,
    )


def _start_command():
    return prepare_attempt_start(
        job_ref="job:alpha",
        provider_ref="provider:nmr-core",
        provider_attempt_key="attempt-alpha",
    )


async def _start_with_response(response: httpx.Response):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: response),
        trust_env=False,
    ) as http_client:
        return await _client(http_client).start_attempt(_start_command())


async def _hello_with_response(response: httpx.Response):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: response),
        trust_env=False,
    ) as http_client:
        return await _client(http_client).publish_hello(_hello_command())


def _hello_command():
    return prepare_provider_hello(
        provider_ref="provider:nmr-core",
        display_name="NMR provider",
        description="Provider description.",
        analysis_offerings=(
            ProviderHelloAnalysisOffering(
                "mol_from_1h_peaks",
                "Structure elucidation.",
            ),
        ),
    )


def _hello_response(*, request: httpx.Request | None = None) -> httpx.Response:
    body = canonical_json_bytes(
        {
            "accepted_at": "2026-07-29T00:00:00Z",
            "provider_ref": "provider:nmr-core",
            "schema_id": PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
        }
    )
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=_BytesStream((body,)),
        request=request,
    )


def _success_response(request: httpx.Request | None = None) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=_BytesStream((b'{"ok":true}',)),
        request=request,
    )


def _inventory_response(
    *, request: httpx.Request | None = None
) -> httpx.Response:
    body = canonical_json_bytes(
        {
            "attempts": [],
            "next_cursor": None,
            "schema_id": "nmr.provider.execution_attempts.list.response.v1",
        }
    )
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=_BytesStream((body,)),
        request=request,
    )


def _feed_body(
    *,
    analysis_kind_ref: str = "mol_from_1h_peaks",
    jobs: list[dict[str, object]] | None = None,
    next_cursor: str | None = None,
) -> bytes:
    return canonical_json_bytes(
        {
            "analysis_kind_ref": analysis_kind_ref,
            "has_provider_execution_attempt": False,
            "jobs": [] if jobs is None else jobs,
            "next_cursor": next_cursor,
            "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID,
        }
    )


def _feed_response(
    *,
    request: httpx.Request | None = None,
    analysis_kind_ref: str = "mol_from_1h_peaks",
    jobs: list[dict[str, object]] | None = None,
    next_cursor: str | None = None,
) -> httpx.Response:
    return httpx.Response(
        200,
        headers={"content-type": "application/json"},
        stream=_BytesStream(
            (
                _feed_body(
                    analysis_kind_ref=analysis_kind_ref,
                    jobs=jobs,
                    next_cursor=next_cursor,
                ),
            )
        ),
        request=request,
    )


def _problem_response(
    status: int,
    *,
    request_id_header: str = "request:test",
    document_updates: dict[str, object] | None = None,
) -> httpx.Response:
    profiles = {
        400: ("urn:nmr-api:problem:bad-request", "Bad request"),
        401: (
            "urn:nmr-api:problem:authentication-failed",
            "Request authentication failed",
        ),
        403: (
            "urn:nmr-api:problem:authorization-denied",
            "Authorization denied",
        ),
        404: ("urn:nmr-api:problem:not-found", "Resource not found"),
        408: (
            "urn:nmr-api:problem:request-body-timeout",
            "Request body timeout",
        ),
        409: ("urn:nmr-api:problem:operation-conflict", "Operation conflict"),
        413: (
            "urn:nmr-api:problem:request-content-too-large",
            "Request content too large",
        ),
        414: ("urn:nmr-api:problem:uri-too-long", "URI too long"),
        431: (
            "urn:nmr-api:problem:request-header-fields-too-large",
            "Request header fields too large",
        ),
        503: ("urn:nmr-api:problem:service-unavailable", "Service unavailable"),
    }
    problem_type, title = profiles[status]
    request_id = "request:test"
    document = {
        "instance": "urn:nmr-api:request:request%3Atest",
        "request_id": request_id,
        "status": status,
        "title": title,
        "type": problem_type,
    }
    codes = {
        400: "provider_request_invalid", 401: "authentication_failed",
        403: "authorization_denied", 404: "resource_not_found",
        408: "request_body_timeout", 409: "operation_conflict",
        413: "request_content_too_large", 414: "request_path_too_large",
        431: "request_header_bytes_too_large", 503: "service_unavailable",
    }
    document.update(code=codes[status], detail="The signed request was rejected.")
    if status == 403:
        document["detail"] = "Check the provider account permissions."
    if document_updates is not None:
        document.update(document_updates)
    body = canonical_json_bytes(document)
    return httpx.Response(
        status,
        headers={
            "content-type": "application/problem+json",
            "x-request-id": request_id_header,
        },
        stream=_BytesStream((body,)),
    )


def _unavailable_response(status: int) -> httpx.Response:
    # The deliberately non-contract body proves that availability classification
    # does not depend on either the API's or the edge's problem-document schema.
    return httpx.Response(
        status,
        headers={"content-type": "application/problem+json"},
        stream=_BytesStream((b"not an API problem document",)),
    )


def _assert_signature(
    case: unittest.TestCase,
    request: httpx.Request,
    *,
    components: tuple[str, ...],
    values: dict[str, str],
    nonce: bytes = _NONCE,
) -> None:
    nonce_text = urlsafe_b64encode(nonce).rstrip(b"=").decode("ascii")
    component_text = " ".join(f'"{component}"' for component in components)
    parameters = (
        f"({component_text});created={_CLOCK};expires={_CLOCK + 300};"
        f'nonce="{nonce_text}";keyid="{_CREDENTIAL_REF}";tag="nmr-api-v1"'
    )
    case.assertEqual(
        request.headers["signature-input"],
        f"sig-operation={parameters}",
    )
    signature_base = "\n".join(
        [f'"{component}": {values[component]}' for component in components]
        + [f'"@signature-params": {parameters}']
    ).encode("ascii")
    parsed = parse_structured_field(
        request.headers["signature"].encode("ascii"),
        tltype="dictionary",
    )
    signature = parsed["sig-operation"][0]
    case.assertEqual(len(signature), 64)
    _PRIVATE_KEY.public_key().verify(signature, signature_base)


def _assert_json_body_signature(
    case: unittest.TestCase,
    request: httpx.Request,
    *,
    nonce: bytes = _NONCE,
) -> None:
    digest = request.headers["content-digest"]
    parsed_digest = parse_structured_field(
        digest.encode("ascii"),
        tltype="dictionary",
    )
    case.assertEqual(
        parsed_digest["sha-256"][0],
        sha256(request.content).digest(),
    )
    _assert_signature(
        case,
        request,
        components=(
            "@method",
            "@authority",
            "@path",
            "@query",
            "content-type",
            "content-digest",
        ),
        values={
            "@method": request.method,
            "@authority": _AUTHORITY,
            "@path": request.url.path,
            "@query": "?",
            "content-type": "application/json",
            "content-digest": digest,
        },
        nonce=nonce,
    )


def _signature_nonce(request: httpx.Request) -> str:
    signature_input = parse_structured_field(
        request.headers["signature-input"].encode("ascii"),
        tltype="dictionary",
    )
    return signature_input["sig-operation"][1]["nonce"]


if __name__ == "__main__":
    unittest.main()
