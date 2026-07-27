from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.controller import SelectedJob
from magnet_provider.job_feed import (
    JOBS_LIST_RESPONSE_SCHEMA_ID,
    JobFeedExhausted,
    traverse_job_feed,
)
from magnet_provider.job_input import AdmittedFeedInputFacts
from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


ANALYSIS_KIND_REF = "mol_from_1h_peaks"


class JobFeedHttpIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_signed_pages_preserve_candidates_and_cursor(self) -> None:
        requests: list[httpx.Request] = []
        responses = iter(
            (
                _page(
                    [_job("job:newer", "2026-07-15T13:00:00Z")],
                    next_cursor="page_two",
                ),
                _page(
                    [
                        _job("job:selected", "2026-07-15T11:30:00Z"),
                        _job("job:older", "2026-07-15T10:30:00Z"),
                    ]
                ),
            )
        )

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_BytesStream((next(responses),)),
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            trust_env=False,
        ) as http_client:
            provider = ProviderHttpClient(
                http_client=http_client,
                profile=ProviderHttpProfile(
                    origin="https://nmr.example",
                    credential_ref="credential:provider:nmr-core",
                    private_key=Ed25519PrivateKey.generate(),
                    http_io_timeout_seconds=1,
                ),
                clock=lambda: 1_700_000_000,
                nonce_source=lambda: b"0123456789abcdef",
            )
            outcomes = [
                outcome
                async for outcome in traverse_job_feed(
                    _generation(),
                    has_provider_execution_attempt=False,
                    page_limit=2,
                    maximum_pages=2,
                    provider_client=provider,
                )
            ]

        self.assertEqual(
            outcomes[:-1],
            [
                SelectedJob(
                    input_facts=AdmittedFeedInputFacts(
                        job_ref=job_ref,
                        input_schema_id="nmr.job.specification.text.v1",
                        input_fingerprint="sha256:" + "a" * 64,
                        input_byte_length=123,
                    ),
                    analysis_kind_ref=ANALYSIS_KIND_REF,
                    created_at=created_at,
                )
                for job_ref, created_at in (
                    ("job:selected", datetime(2026, 7, 15, 11, 30, tzinfo=UTC)),
                    ("job:older", datetime(2026, 7, 15, 10, 30, tzinfo=UTC)),
                )
            ],
        )
        self.assertIs(type(outcomes[-1]), JobFeedExhausted)
        self.assertEqual(
            [request.url.raw_path for request in requests],
            [
                (
                    b"/provider/v1/jobs?analysis_kind_ref=mol_from_1h_peaks"
                    b"&has_provider_execution_attempt=false&limit=2"
                ),
                (
                    b"/provider/v1/jobs?analysis_kind_ref=mol_from_1h_peaks"
                    b"&has_provider_execution_attempt=false"
                    b"&limit=2&cursor=page_two"
                ),
            ],
        )
        self.assertTrue(
            all(
                request.url.path == "/provider/v1/jobs"
                and request.method == "GET"
                for request in requests
            )
        )


class _BytesStream(httpx.AsyncByteStream):
    """Yield unread response bytes through the adapter's streaming boundary."""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _job(job_ref: str, created_at: str) -> dict[str, object]:
    return {
        "analysis_kind_ref": ANALYSIS_KIND_REF,
        "created_at": created_at,
        "input_byte_length": 123,
        "input_fingerprint": "sha256:" + "a" * 64,
        "input_schema_id": "nmr.job.specification.text.v1",
        "job_ref": job_ref,
    }


def _page(
    jobs: list[dict[str, object]],
    *,
    next_cursor: str | None = None,
) -> bytes:
    return canonical_json_bytes(
        {
            "analysis_kind_ref": ANALYSIS_KIND_REF,
            "has_provider_execution_attempt": False,
            "jobs": jobs,
            "next_cursor": next_cursor,
            "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID,
        }
    )


def _generation() -> RunGenerationIdentity:
    return RunGenerationIdentity(
        provider_ref="provider:nmr-core",
        analysis_kind_ref=ANALYSIS_KIND_REF,
        generation_id="feed-integration",
        scope=CreatedAtWindow(
            not_before=datetime(2026, 7, 15, 10, tzinfo=UTC),
            not_after=datetime(2026, 7, 15, 12, tzinfo=UTC),
        ),
    )


if __name__ == "__main__":
    unittest.main()
