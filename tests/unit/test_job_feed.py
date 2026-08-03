from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.job_feed import (
    JOBS_LIST_RESPONSE_SCHEMA_ID,
    MAX_JOB_FEED_PAGE_ITEMS,
    MAX_JOB_FEED_QUERY_BYTES,
    MAX_JOB_FEED_RESPONSE_BYTES,
    JobFeedError,
    JobFeedExhausted,
    JobFeedPage,
    JobFeedPageBudgetReached,
    JobFeedTraversalOutcome,
    JobFeedUnavailable,
    SelectedJob,
    parse_job_feed_page,
    render_job_feed_query,
    require_provider_job_feed_client,
    traverse_job_feed,
)
from magnet_provider.job_input import AdmittedFeedInputFacts
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


ANALYSIS_KIND_REF = "mol_from_1h_peaks"


class ProviderJobFeedClientTests(unittest.TestCase):
    def test_validator_returns_exact_client_without_invoking_port(self) -> None:
        port = Mock()
        client = SimpleNamespace(read_job_feed_page=port)

        self.assertIs(require_provider_job_feed_client(client), client)
        port.assert_not_called()

    def test_validator_rejects_missing_or_noncallable_port(self) -> None:
        for client in (object(), SimpleNamespace(read_job_feed_page=object())):
            with self.subTest(client=client), self.assertRaises(TypeError):
                require_provider_job_feed_client(client)


class SelectedJobTests(unittest.TestCase):
    def test_retains_exact_validated_selection(self) -> None:
        input_facts = AdmittedFeedInputFacts(
            job_ref="job:selected",
            input_schema_id="nmr.job.specification.text.v1",
            input_fingerprint="sha256:" + "a" * 64,
            input_byte_length=123,
        )
        created_at = datetime(2026, 7, 15, 12, tzinfo=UTC)

        selected = SelectedJob(
            input_facts=input_facts,
            analysis_kind_ref=ANALYSIS_KIND_REF,
            created_at=created_at,
        )

        self.assertIs(selected.input_facts, input_facts)
        self.assertEqual(selected.analysis_kind_ref, ANALYSIS_KIND_REF)
        self.assertIs(selected.created_at, created_at)

    def test_rejects_each_invalid_selection_field_with_closed_reason(self) -> None:
        input_facts = AdmittedFeedInputFacts(
            job_ref="job:selected",
            input_schema_id="nmr.job.specification.text.v1",
            input_fingerprint="sha256:" + "a" * 64,
            input_byte_length=123,
        )
        cases = (
            (
                {
                    "input_facts": object(),
                    "analysis_kind_ref": ANALYSIS_KIND_REF,
                    "created_at": datetime(2026, 7, 15, 12, tzinfo=UTC),
                },
                "input_facts_type",
            ),
            (
                {
                    "input_facts": input_facts,
                    "analysis_kind_ref": "INVALID",
                    "created_at": datetime(2026, 7, 15, 12, tzinfo=UTC),
                },
                "analysis_kind_ref",
            ),
            (
                {
                    "input_facts": input_facts,
                    "analysis_kind_ref": ANALYSIS_KIND_REF,
                    "created_at": datetime(2026, 7, 15, 12),
                },
                "created_at",
            ),
        )
        for arguments, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(JobFeedError) as caught:
                    SelectedJob(**arguments)
                self.assertEqual(caught.exception.reason, reason)


def _job(
    job_ref: str,
    created_at: str,
    **changes: object,
) -> dict[str, object]:
    value: dict[str, object] = {
        "analysis_kind_ref": ANALYSIS_KIND_REF,
        "created_at": created_at,
        "input_byte_length": 123,
        "input_fingerprint": "sha256:" + "a" * 64,
        "input_schema_id": "nmr.job.specification.text.v1",
        "job_ref": job_ref,
    }
    value.update(changes)
    return value


def _page(
    jobs: list[dict[str, object]],
    *,
    next_cursor: object = None,
    **changes: object,
) -> bytes:
    value: dict[str, object] = {
        "analysis_kind_ref": ANALYSIS_KIND_REF,
        "has_provider_execution_attempt": False,
        "jobs": jobs,
        "next_cursor": next_cursor,
        "schema_id": JOBS_LIST_RESPONSE_SCHEMA_ID,
    }
    value.update(changes)
    return canonical_json_bytes(value)


class JobFeedQueryTests(unittest.TestCase):
    def test_renders_one_deterministic_query_and_preserves_cursor(self) -> None:
        self.assertEqual(
            render_job_feed_query(
                analysis_kind_ref=ANALYSIS_KIND_REF,
                has_provider_execution_attempt=True,
                limit=100,
                cursor="opaque_-cursor",
            ),
            (
                b"analysis_kind_ref=mol_from_1h_peaks"
                b"&has_provider_execution_attempt=true&limit=100"
                b"&cursor=opaque_-cursor"
            ),
        )
        self.assertEqual(
            render_job_feed_query(
                analysis_kind_ref=ANALYSIS_KIND_REF,
                has_provider_execution_attempt=False,
                limit=1,
            ),
            (
                b"analysis_kind_ref=mol_from_1h_peaks"
                b"&has_provider_execution_attempt=false&limit=1"
            ),
        )

    def test_rejects_invalid_fields_and_oversize_full_query(self) -> None:
        cases = (
            (
                {"analysis_kind_ref": "", "limit": 1},
                "invalid_analysis_kind_ref",
            ),
            (
                {"analysis_kind_ref": ANALYSIS_KIND_REF, "limit": True},
                "invalid_limit",
            ),
            (
                {
                    "analysis_kind_ref": ANALYSIS_KIND_REF,
                    "has_provider_execution_attempt": 1,
                    "limit": 1,
                },
                "invalid_has_provider_execution_attempt",
            ),
            (
                {"analysis_kind_ref": ANALYSIS_KIND_REF, "limit": 101},
                "invalid_limit",
            ),
            (
                {
                    "analysis_kind_ref": ANALYSIS_KIND_REF,
                    "limit": 1,
                    "cursor": "a",
                },
                "invalid_cursor",
            ),
            (
                {
                    "analysis_kind_ref": ANALYSIS_KIND_REF,
                    "limit": 1,
                    "cursor": "a" * 3_000,
                },
                "query_too_large",
            ),
        )
        for arguments, reason in cases:
            with self.subTest(reason=reason):
                arguments = {
                    "has_provider_execution_attempt": False,
                    **arguments,
                }
                with self.assertRaises(JobFeedError) as caught:
                    render_job_feed_query(**arguments)
                self.assertEqual(caught.exception.reason, reason)


class JobFeedPageTests(unittest.TestCase):
    def test_parses_complete_ordered_page_into_existing_selected_jobs(self) -> None:
        page = parse_job_feed_page(
            _page(
                [
                    _job("job:alpha", "2026-07-15T12:00:00Z"),
                    _job("job:beta", "2026-07-15T12:00:00Z"),
                    _job("job:older", "2026-07-15T11:59:59.000001Z"),
                ],
                next_cursor="opaque_-cursor",
            ),
            analysis_kind_ref=ANALYSIS_KIND_REF,
            has_provider_execution_attempt=False,
            limit=3,
        )

        self.assertEqual(
            [job.input_facts.job_ref for job in page.jobs],
            ["job:alpha", "job:beta", "job:older"],
        )
        self.assertEqual(page.jobs[0].analysis_kind_ref, ANALYSIS_KIND_REF)
        self.assertEqual(
            page.jobs[0].created_at.isoformat(),
            "2026-07-15T12:00:00+00:00",
        )
        self.assertEqual(page.next_cursor, "opaque_-cursor")

    def test_rejects_noncanonical_or_unbound_page(self) -> None:
        valid_job = _job("job:alpha", "2026-07-15T12:00:00Z")
        cases = (
            (_page([valid_job]) + b" ", "invalid_response_json"),
            (_page([valid_job], schema_id="other"), "wrong_response_schema_id"),
            (
                _page([valid_job], analysis_kind_ref="other"),
                "analysis_kind_ref_mismatch",
            ),
            (
                _page([valid_job], has_provider_execution_attempt=True),
                "has_provider_execution_attempt_mismatch",
            ),
            (
                _page([valid_job], extra="field"),
                "invalid_response_shape",
            ),
            (
                _page(
                    [
                        _job(
                            "job:alpha",
                            "2026-07-15T12:00:00Z",
                            analysis_kind_ref="other",
                        )
                    ]
                ),
                "job_analysis_kind_ref_mismatch",
            ),
            (
                _page(
                    [
                        _job(
                            "job:alpha",
                            "2026-07-15 12:00:00+00:00",
                        )
                    ]
                ),
                "invalid_created_at",
            ),
            (
                _page([_job("job:alpha", "2026-07-15T12:00:00Z", extra=1)]),
                "invalid_job_shape",
            ),
            (
                _page(
                    [
                        _job(
                            "job:alpha",
                            "2026-07-15T12:00:00Z",
                            input_schema_id="other",
                        )
                    ]
                ),
                "invalid_input_schema_id",
            ),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(JobFeedError) as caught:
                    parse_job_feed_page(
                        raw,
                        analysis_kind_ref=ANALYSIS_KIND_REF,
                        has_provider_execution_attempt=False,
                        limit=3,
                    )
                self.assertEqual(caught.exception.reason, reason)

    def test_rejects_invalid_page_order_identity_and_continuation(self) -> None:
        first = _job("job:first", "2026-07-15T12:00:00Z")
        cases = (
            (
                _page(
                    [
                        _job("job:older", "2026-07-15T11:00:00Z"),
                        _job("job:newer", "2026-07-15T12:00:00Z"),
                    ]
                ),
                "invalid_job_order",
            ),
            (
                _page(
                    [
                        _job("job:beta", "2026-07-15T12:00:00Z"),
                        _job("job:alpha", "2026-07-15T12:00:00Z"),
                    ]
                ),
                "invalid_job_order",
            ),
            (_page([first, first]), "duplicate_job_ref"),
            (_page([], next_cursor="opaque_-cursor"), "empty_page_with_cursor"),
            (_page([first], next_cursor="a"), "invalid_cursor"),
            (_page([first], next_cursor="a" * 2024), "query_too_large"),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason):
                with self.assertRaises(JobFeedError) as caught:
                    parse_job_feed_page(
                        raw,
                        analysis_kind_ref=ANALYSIS_KIND_REF,
                        has_provider_execution_attempt=False,
                        limit=2,
                    )
                self.assertEqual(caught.exception.reason, reason)

    def test_enforces_requested_item_and_local_response_bounds(self) -> None:
        jobs = [
            _job(f"job:{index:03d}", "2026-07-15T12:00:00Z")
            for index in range(2)
        ]
        with self.assertRaises(JobFeedError) as caught:
            parse_job_feed_page(
                _page(jobs),
                analysis_kind_ref=ANALYSIS_KIND_REF,
                has_provider_execution_attempt=False,
                limit=1,
            )
        self.assertEqual(caught.exception.reason, "too_many_jobs")

        with self.assertRaises(JobFeedError) as caught:
            parse_job_feed_page(
                b"x" * (MAX_JOB_FEED_RESPONSE_BYTES + 1),
                analysis_kind_ref=ANALYSIS_KIND_REF,
                has_provider_execution_attempt=False,
                limit=1,
            )
        self.assertEqual(caught.exception.reason, "response_too_large")

    def test_route_ceiling_contains_all_field_extremes(self) -> None:
        analysis_kind_ref = "a" * 128
        query_without_cursor = render_job_feed_query(
            analysis_kind_ref=analysis_kind_ref,
            has_provider_execution_attempt=False,
            limit=MAX_JOB_FEED_PAGE_ITEMS,
        )
        cursor_length = MAX_JOB_FEED_QUERY_BYTES - len(query_without_cursor) - len(
            b"&cursor="
        )
        if cursor_length % 4 == 1:
            cursor_length -= 1
        jobs = [
            _job(
                "job:" + f"{index:03d}" + "a" * 121,
                "2026-07-15T12:00:00.000001Z",
                analysis_kind_ref=analysis_kind_ref,
                input_byte_length=65_536,
            )
            for index in range(MAX_JOB_FEED_PAGE_ITEMS)
        ]
        raw = _page(
            jobs,
            next_cursor="a" * cursor_length,
            analysis_kind_ref=analysis_kind_ref,
        )

        self.assertLess(len(raw), MAX_JOB_FEED_RESPONSE_BYTES)
        page = parse_job_feed_page(
            raw,
            analysis_kind_ref=analysis_kind_ref,
            has_provider_execution_attempt=False,
            limit=MAX_JOB_FEED_PAGE_ITEMS,
        )
        self.assertEqual(len(page.jobs), MAX_JOB_FEED_PAGE_ITEMS)


class JobFeedTraversalTests(unittest.IsolatedAsyncioTestCase):
    async def test_suspends_before_fetching_beyond_yielded_candidate(self) -> None:
        first = _parsed_page(
            [_job("job:first", "2026-07-15T11:45:00Z")],
            next_cursor="page_two",
        )
        second = _parsed_page(
            [_job("job:second", "2026-07-15T11:30:00Z")],
        )
        client = _FeedScript((first, second))
        traversal = traverse_job_feed(
            _generation(),
            has_provider_execution_attempt=False,
            page_limit=1,
            maximum_pages=2,
            provider_client=client,
        )

        self.assertEqual(await anext(traversal), first.jobs[0])
        self.assertEqual(client.calls, [(ANALYSIS_KIND_REF, False, 1, None)])
        self.assertEqual(await anext(traversal), second.jobs[0])
        self.assertEqual(
            client.calls[-1],
            (ANALYSIS_KIND_REF, False, 1, "page_two"),
        )
        self.assertIs(type(await anext(traversal)), JobFeedExhausted)
        with self.assertRaises(StopAsyncIteration):
            await anext(traversal)

    async def test_yields_every_in_window_job_across_serial_pages(self) -> None:
        first = _parsed_page(
            [_job("job:newer", "2026-07-15T13:00:00Z")],
            next_cursor="page_two",
        )
        selected_page = _parsed_page(
            [
                _job("job:selected", "2026-07-15T11:30:00Z"),
                _job("job:older", "2026-07-15T10:30:00Z"),
            ]
        )
        client = _FeedScript((first, selected_page))

        outcomes = await _traverse(client)

        self.assertEqual(outcomes[:-1], list(selected_page.jobs))
        self.assertIs(type(outcomes[-1]), JobFeedExhausted)
        self.assertEqual(
            client.calls,
            [
                (ANALYSIS_KIND_REF, False, 2, None),
                (ANALYSIS_KIND_REF, False, 2, "page_two"),
            ],
        )

    async def test_stops_on_older_job_or_terminal_page(self) -> None:
        cases = (
            (
                _parsed_page(
                    [_job("job:old", "2026-07-15T09:59:59Z")],
                    next_cursor="unused_cursor_",
                ),
                1,
            ),
            (_parsed_page([]), 1),
        )
        for page, expected_calls in cases:
            with self.subTest(jobs=len(page.jobs)):
                client = _FeedScript((page, JobFeedUnavailable()))
                outcomes = await _traverse(client)
                self.assertEqual(len(outcomes), 1)
                self.assertIs(type(outcomes[0]), JobFeedExhausted)
                self.assertEqual(len(client.calls), expected_calls)

    async def test_distinguishes_page_budget_from_exhaustion(self) -> None:
        page = _parsed_page(
            [_job("job:selected", "2026-07-15T11:30:00Z")],
            next_cursor="morejobs",
        )
        client = _FeedScript((page,))

        outcomes = await _traverse(
            client,
            page_limit=1,
            maximum_pages=1,
        )

        self.assertEqual(outcomes[:-1], list(page.jobs))
        self.assertIs(type(outcomes[1]), JobFeedPageBudgetReached)
        self.assertIs(outcomes[1].has_provider_execution_attempt, False)

    async def test_rejects_page_from_a_different_provider_attempt_view(self) -> None:
        client = _FeedScript(
            (
                JobFeedPage(
                    has_provider_execution_attempt=True,
                    jobs=(),
                    next_cursor=None,
                ),
            )
        )
        with self.assertRaises(JobFeedError) as caught:
            await _traverse(client)
        self.assertEqual(
            caught.exception.reason,
            "has_provider_execution_attempt_mismatch",
        )

    async def test_rejects_cross_page_order_before_selection(self) -> None:
        first = _parsed_page(
            [_job("job:beta", "2026-07-15T13:00:00Z")],
            next_cursor="page_two",
        )
        second = _parsed_page(
            [_job("job:alpha", "2026-07-15T13:00:00Z")],
        )

        with self.assertRaises(JobFeedError) as caught:
            await _traverse(
                _FeedScript((first, second)),
                page_limit=1,
                maximum_pages=2,
            )
        self.assertEqual(caught.exception.reason, "invalid_job_order")

    async def test_validates_budget_values_before_delivery(self) -> None:
        for page_limit, maximum_pages, reason in (
            (True, 1, "invalid_limit"),
            (1, 0, "invalid_maximum_pages"),
            (1, True, "invalid_maximum_pages"),
        ):
            with self.subTest(reason=reason):
                client = _FeedScript((JobFeedUnavailable(),))
                with self.assertRaises(JobFeedError) as caught:
                    await _traverse(
                        client,
                        page_limit=page_limit,
                        maximum_pages=maximum_pages,
                    )
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(client.calls, [])

async def _traverse(
    client: _FeedScript,
    *,
    generation: RunGenerationIdentity | None = None,
    page_limit: int = 2,
    maximum_pages: int = 2,
) -> list[JobFeedTraversalOutcome]:
    return [
        outcome
        async for outcome in traverse_job_feed(
            _generation() if generation is None else generation,
            has_provider_execution_attempt=False,
            page_limit=page_limit,
            maximum_pages=maximum_pages,
            provider_client=client,
        )
    ]


def _parsed_page(
    jobs: list[dict[str, object]],
    *,
    next_cursor: str | None = None,
) -> JobFeedPage:
    return parse_job_feed_page(
        _page(jobs, next_cursor=next_cursor),
        analysis_kind_ref=ANALYSIS_KIND_REF,
        has_provider_execution_attempt=False,
        limit=max(1, len(jobs)),
    )


def _generation(
    *,
    analysis_kind_ref: str = ANALYSIS_KIND_REF,
) -> RunGenerationIdentity:
    return RunGenerationIdentity(
        provider_ref="provider:nmr-core",
        analysis_kind_ref=analysis_kind_ref,
        generation_id="feed-test",
        scope=CreatedAtWindow(
            not_before=datetime(2026, 7, 15, 10, tzinfo=UTC),
            not_after=datetime(2026, 7, 15, 12, tzinfo=UTC),
        ),
    )


class _FeedScript:
    def __init__(
        self,
        outcomes: tuple[JobFeedPage | JobFeedUnavailable, ...],
    ) -> None:
        self._outcomes = iter(outcomes)
        self.calls: list[tuple[str, bool, int, str | None]] = []

    async def read_job_feed_page(
        self,
        *,
        analysis_kind_ref: str,
        has_provider_execution_attempt: bool,
        limit: int,
        cursor: str | None,
    ) -> JobFeedPage | JobFeedUnavailable:
        self.calls.append(
            (
                analysis_kind_ref,
                has_provider_execution_attempt,
                limit,
                cursor,
            )
        )
        return next(self._outcomes)


if __name__ == "__main__":
    unittest.main()
