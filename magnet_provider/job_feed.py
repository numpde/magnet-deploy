"""Traverse SDK-admitted Job pages under Magnet's generation policy."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
import re
from typing import TypeAlias

from provider_core.api import ProviderAPI
from provider_core.validation.upstream.nmr.v1.job_feed import DiscoveredJob
from magnet_provider.run_generation import RunGenerationIdentity, run_generation_admits


_SAFE_FAILURE_REASON = re.compile(r"[a-z0-9_:]{1,160}", re.ASCII)


class JobFeedError(ValueError):
    """A traversal cannot apply its generation policy to the observed page."""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or _SAFE_FAILURE_REASON.fullmatch(reason) is None:
            raise TypeError("reason must be a bounded safe identifier")
        self.reason = reason
        super().__init__(f"provider Job feed rejected: {reason}")


@dataclass(frozen=True, slots=True)
class JobFeedExhausted:
    """The bounded feed ended, or passed below the generation window."""


@dataclass(frozen=True, slots=True)
class JobFeedPageBudgetReached:
    """A continuation remains after the explicit page budget was consumed."""

    has_provider_execution_attempt: bool


JobFeedTraversalOutcome: TypeAlias = DiscoveredJob | JobFeedExhausted | JobFeedPageBudgetReached


async def traverse_job_feed(
    generation: RunGenerationIdentity,
    *,
    has_provider_execution_attempt: bool,
    page_limit: int,
    maximum_pages: int,
    intake_api: ProviderAPI,
) -> AsyncIterator[JobFeedTraversalOutcome]:
    """Suspend between candidates while retaining cursor and ordering evidence."""

    if type(maximum_pages) is not int or maximum_pages < 1:
        raise JobFeedError("invalid_maximum_pages")
    cursor = None
    previous_key: tuple[datetime, str] | None = None
    for _ in range(maximum_pages):
        page = await intake_api.jobs(
            analysis_kind_ref=generation.analysis_kind_ref,
            has_provider_execution_attempt=has_provider_execution_attempt,
            limit=page_limit,
            cursor=cursor,
            owner=intake_api,
        )
        # The early window cutoff relies on the entire page being ordered,
        # including its boundary with the preceding page, before any selection.
        for job in page.jobs:
            key = (job.created_at, job.input.job_ref)
            if previous_key is not None and not _precedes(previous_key, key):
                raise JobFeedError("invalid_job_order")
            previous_key = key
        for job in page.jobs:
            if generation.scope.not_after is not None and job.created_at >= generation.scope.not_after:
                continue
            if run_generation_admits(generation, created_at=job.created_at):
                yield job
            else:
                yield JobFeedExhausted()
                return
        if page.next_cursor is None:
            yield JobFeedExhausted()
            return
        cursor = page.next_cursor
    yield JobFeedPageBudgetReached(has_provider_execution_attempt)


def _precedes(previous: tuple[datetime, str], current: tuple[datetime, str]) -> bool:
    previous_created_at, previous_job_ref = previous
    current_created_at, current_job_ref = current
    if previous_created_at != current_created_at:
        return previous_created_at > current_created_at
    return previous_job_ref < current_job_ref
