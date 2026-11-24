from __future__ import annotations

from datetime import UTC, datetime
import unittest

from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob, JobPage
from provider_core.validation.upstream.nmr.v1.job_input import FeedInputFacts
from magnet_provider.job_feed import (
    JobFeedError, JobFeedExhausted, JobFeedPageBudgetReached, traverse_job_feed,
)
from magnet_provider.run_generation import CreatedAtWindow, RunGenerationIdentity


ANALYSIS_KIND_REF = "mol_from_1h_peaks"


class JobFeedTraversalTests(unittest.IsolatedAsyncioTestCase):
    async def test_suspends_before_fetching_beyond_yielded_candidate(self) -> None:
        first = _page(
            [_job("job:first", "2026-07-15T11:45:00Z")],
            next_cursor="page_two",
        )
        second = _page(
            [_job("job:second", "2026-07-15T11:30:00Z")],
        )
        client = _FeedScript((first, second))
        traversal = traverse_job_feed(
            _generation(),
            has_provider_execution_attempt=False,
            page_limit=1,
            maximum_pages=2,
            intake_api=client,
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
        first = _page(
            [_job("job:newer", "2026-07-15T13:00:00Z")],
            next_cursor="page_two",
        )
        selected_page = _page(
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
                _page(
                    [_job("job:old", "2026-07-15T09:59:59Z")],
                    next_cursor="unused_cursor_",
                ),
                1,
            ),
            (_page([]), 1),
        )
        for page, expected_calls in cases:
            with self.subTest(jobs=len(page.jobs)):
                client = _FeedScript((page, _page([])))
                outcomes = await _traverse(client)
                self.assertEqual(len(outcomes), 1)
                self.assertIs(type(outcomes[0]), JobFeedExhausted)
                self.assertEqual(len(client.calls), expected_calls)


    async def test_distinguishes_page_budget_from_exhaustion(self) -> None:
        page = _page(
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


    async def test_rejects_cross_page_order_before_selection(self) -> None:
        first = _page(
            [_job("job:beta", "2026-07-15T13:00:00Z")],
            next_cursor="page_two",
        )
        second = _page(
            [_job("job:alpha", "2026-07-15T13:00:00Z")],
        )

        with self.assertRaises(JobFeedError) as caught:
            await _traverse(
                _FeedScript((first, second)),
                page_limit=1,
                maximum_pages=2,
            )
        self.assertEqual(caught.exception.reason, "invalid_job_order")


    async def test_checks_full_page_order_before_yielding_a_candidate(self):
        page = _page([
            _job("job:older", "2026-07-15T10:30:00Z"),
            _job("job:newer", "2026-07-15T11:30:00Z"),
        ])
        traversal = traverse_job_feed(
            _generation(), has_provider_execution_attempt=False,
            page_limit=2, maximum_pages=1, intake_api=_FeedScript((page,)),
        )
        with self.assertRaises(JobFeedError) as caught:
            await anext(traversal)
        self.assertEqual(caught.exception.reason, "invalid_job_order")

    async def test_empty_continuation_advances_and_consumes_page_budget(self):
        first = _job("job:alpha", "2026-07-15T11:30:00Z")
        second = _job("job:beta", "2026-07-15T11:30:00Z")
        pages = (
            _page([first], next_cursor="page_two"),
            _page([], next_cursor="page_three"),
            _page([second]),
        )
        client = _FeedScript(pages)
        outcomes = await _traverse(client, maximum_pages=3)
        self.assertEqual(outcomes[:-1], [first, second])
        self.assertIs(type(outcomes[-1]), JobFeedExhausted)
        self.assertEqual(client.calls[-1][-1], "page_three")

        client = _FeedScript((_page([], next_cursor="page_two"),) * 2)
        outcomes = await _traverse(client)
        self.assertEqual(outcomes, [JobFeedPageBudgetReached(False)])
        self.assertEqual(len(client.calls), 2)

    async def test_rejects_invalid_local_page_budget_before_delivery(self):
        for maximum_pages in (0, True):
            client = _FeedScript(())
            with self.assertRaises(JobFeedError):
                await _traverse(client, maximum_pages=maximum_pages)
            self.assertEqual(client.calls, [])


async def _traverse(client, *, page_limit=2, maximum_pages=2):
    return [outcome async for outcome in traverse_job_feed(
        _generation(), has_provider_execution_attempt=False,
        page_limit=page_limit, maximum_pages=maximum_pages, intake_api=client,
    )]


def _job(job_ref, created_at):
    return DiscoveredJob(
        input=FeedInputFacts(job_ref, "nmr.job.specification.text.v1", "sha256:" + "a" * 64, 123),
        analysis_kind_ref=ANALYSIS_KIND_REF,
        created_at=datetime.fromisoformat(created_at),
    )


def _page(jobs, *, next_cursor=None):
    return JobPage(ANALYSIS_KIND_REF, False, tuple(jobs), next_cursor)


def _generation():
    return RunGenerationIdentity(
        provider_ref="provider:nmr-core", analysis_kind_ref=ANALYSIS_KIND_REF,
        generation_id="feed-test", scope=CreatedAtWindow(
            not_before=datetime(2026, 7, 15, 10, tzinfo=UTC),
            not_after=datetime(2026, 7, 15, 12, tzinfo=UTC),
        ),
    )


class _FeedScript:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    async def jobs(self, *, analysis_kind_ref, has_provider_execution_attempt, limit, cursor, owner):
        if owner is not self:
            raise AssertionError("Discovery must use its intake API owner")
        self.calls.append((analysis_kind_ref, has_provider_execution_attempt, limit, cursor))
        return next(self.pages)
