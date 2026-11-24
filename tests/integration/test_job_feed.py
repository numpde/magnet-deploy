from __future__ import annotations

from datetime import UTC, datetime
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx

from magnet_provider.canonical_json import canonical_json_bytes
from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob
from magnet_provider.job_feed import JobFeedExhausted, traverse_job_feed
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts
from provider_core.api import ProviderAPI
from provider_core.adapters.nmr.v1.signing import SigningIdentity
from provider_core.transport import HttpResponse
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

        transport = _FeedTransport(responses, requests)
        provider = ProviderAPI(
            SigningIdentity("https://nmr.example", "credential:provider:nmr-core", Ed25519PrivateKey.generate()),
            transport, expected_topology="dev-local",
        )
        try:
            outcomes = [outcome async for outcome in traverse_job_feed(
                _generation(), has_provider_execution_attempt=False,
                page_limit=2, maximum_pages=2, intake_api=provider,
            )]
        finally:
            await provider.retire(owner=provider)

        self.assertEqual(
            outcomes[:-1],
            [
                DiscoveredJob(
                    input=FeedInputFacts(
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


class _FeedTransport:
    retirement_confirmed = True
    pending_owner = None
    last_failure = None

    def __init__(self, responses, requests):
        self.responses = responses
        self.requests = requests
        self.owner = None

    async def exchange(self, request, *, maximum_bytes, owner):
        if self.owner is not None and self.owner is not owner:
            raise AssertionError("Discovery changed transport owner")
        self.owner = owner
        self.requests.append(request)
        return HttpResponse(200, (
            (b"content-type", b"application/json"), (b"cache-control", b"no-store"),
            (b"nmr-api-topology", b"dev-local"), (b"x-request-id", b"request:test"),
        ), next(self.responses))

    async def retire(self, *, owner):
        if owner is not self.owner:
            raise AssertionError("Discovery retirement changed transport owner")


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
            "schema_id": "nmr.provider.jobs.list.response.v1",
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
