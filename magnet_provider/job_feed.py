"""Validate and traverse the provider API's bounded Job-discovery feed."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
import re
from typing import cast, Protocol, TypeAlias

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.job_input import AdmittedFeedInputFacts, JobInputError
import magnet_provider.provider_protocol as _provider_protocol
from magnet_provider.protocol_values import (
    MAX_JOB_FEED_PAGE_ITEMS,
    parse_api_utc_timestamp,
)
from magnet_provider.run_generation import (
    RunGenerationIdentity,
    run_generation_admits,
)


JOBS_LIST_RESPONSE_SCHEMA_ID = "nmr.provider.jobs.list.response.v1"
# Local cap for the complete signed target, including the opaque cursor.
MAX_JOB_FEED_QUERY_BYTES = 2_048
# Bound to the published route response budget by test_protocol_projection.py.
MAX_JOB_FEED_RESPONSE_BYTES = 65_536

_CURSOR = re.compile(
    r"(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-]{2}|[A-Za-z0-9_-]{3})?",
    re.ASCII,
)
_PAGE_FIELDS = {
    "analysis_kind_ref",
    "has_provider_execution_attempt",
    "jobs",
    "next_cursor",
    "schema_id",
}
_ITEM_FIELDS = {
    "analysis_kind_ref",
    "created_at",
    "input_byte_length",
    "input_fingerprint",
    "input_schema_id",
    "job_ref",
}
_JobFeedOrderKey = tuple[datetime, str]
_SAFE_FAILURE_REASON = re.compile(r"[a-z0-9_:]{1,160}", re.ASCII)


class JobFeedError(ValueError):
    """A local query or untrusted Job-feed page violates its exact contract."""

    def __init__(self, reason: str) -> None:
        if (
            type(reason) is not str
            or _SAFE_FAILURE_REASON.fullmatch(reason) is None
        ):
            raise TypeError("reason must be a bounded safe identifier")
        self.reason = reason
        super().__init__(f"provider Job feed rejected: {reason}")


@dataclass(frozen=True, slots=True)
class SelectedJob:
    input_facts: AdmittedFeedInputFacts
    analysis_kind_ref: str
    created_at: datetime

    def __post_init__(self) -> None:
        if type(self.input_facts) is not AdmittedFeedInputFacts:
            raise JobFeedError("input_facts_type")
        if not is_analysis_kind_ref(self.analysis_kind_ref):
            raise JobFeedError("analysis_kind_ref")
        if (
            type(self.created_at) is not datetime
            or self.created_at.tzinfo is not UTC
        ):
            raise JobFeedError("created_at")


@dataclass(frozen=True, slots=True)
class JobFeedExhausted:
    """The bounded feed ended, or passed below the generation window."""


@dataclass(frozen=True, slots=True)
class JobFeedPageBudgetReached:
    """A continuation remains after the explicit page budget was consumed."""

    has_provider_execution_attempt: bool

    def __post_init__(self) -> None:
        _require_has_provider_execution_attempt(
            self.has_provider_execution_attempt
        )


@dataclass(frozen=True, slots=True)
class JobFeedUnavailable:
    """The read-only feed could not produce an authoritative page."""

    retry_after_seconds: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class JobFeedPage:
    has_provider_execution_attempt: bool
    jobs: tuple[SelectedJob, ...]
    next_cursor: str | None

    def __post_init__(self) -> None:
        _require_has_provider_execution_attempt(
            self.has_provider_execution_attempt
        )
        if type(self.jobs) is not tuple or any(
            type(job) is not SelectedJob for job in self.jobs
        ):
            raise JobFeedError("jobs_type")
        if len(self.jobs) > MAX_JOB_FEED_PAGE_ITEMS:
            raise JobFeedError("too_many_jobs")
        if len({job.input_facts.job_ref for job in self.jobs}) != len(self.jobs):
            raise JobFeedError("duplicate_job_ref")
        if not _jobs_follow_feed_order(self.jobs):
            raise JobFeedError("invalid_job_order")
        _require_optional_cursor(self.next_cursor)
        if not self.jobs and self.next_cursor is not None:
            raise JobFeedError("empty_page_with_cursor")


class ProviderJobFeedClient(Protocol):
    async def read_job_feed_page(
        self,
        *,
        analysis_kind_ref: str,
        has_provider_execution_attempt: bool,
        limit: int,
        cursor: str | None,
    ) -> (
        JobFeedPage
        | JobFeedUnavailable
        | _provider_protocol.ProviderProtocolFailure
    ): ...


def require_provider_job_feed_client(
    value: object,
    /,
) -> ProviderJobFeedClient:
    if not callable(getattr(value, "read_job_feed_page", None)):
        raise TypeError("provider Job-feed client port is invalid")
    return cast(ProviderJobFeedClient, value)


JobFeedTraversalOutcome: TypeAlias = (
    SelectedJob
    | JobFeedExhausted
    | JobFeedPageBudgetReached
    | JobFeedUnavailable
    | _provider_protocol.ProviderProtocolFailure
)


async def traverse_job_feed(
    generation: RunGenerationIdentity,
    *,
    has_provider_execution_attempt: bool,
    page_limit: int,
    maximum_pages: int,
    provider_client: ProviderJobFeedClient,
) -> AsyncIterator[JobFeedTraversalOutcome]:
    """Yield ordered candidates, then one terminal bounded-traversal fact.

    Suspending after a candidate retains the cursor, cross-page ordering
    evidence, and page budget. A caller may therefore process each candidate
    before asking for the next without restarting at the newest feed page.
    """

    if type(generation) is not RunGenerationIdentity:
        raise TypeError("generation must be an exact RunGenerationIdentity")
    _require_has_provider_execution_attempt(has_provider_execution_attempt)
    _require_limit(page_limit)
    if type(maximum_pages) is not int or maximum_pages < 1:
        raise JobFeedError("invalid_maximum_pages")
    # Validate the complete first signed target at the orchestration seam;
    # alternate structural adapters must not receive an undeliverable query.
    render_job_feed_query(
        analysis_kind_ref=generation.analysis_kind_ref,
        has_provider_execution_attempt=has_provider_execution_attempt,
        limit=page_limit,
    )

    cursor: str | None = None
    previous_last_key: _JobFeedOrderKey | None = None
    for _ in range(maximum_pages):
        outcome = await provider_client.read_job_feed_page(
            analysis_kind_ref=generation.analysis_kind_ref,
            has_provider_execution_attempt=has_provider_execution_attempt,
            limit=page_limit,
            cursor=cursor,
        )
        if type(outcome) in {
            JobFeedUnavailable,
            _provider_protocol.ProviderProtocolFailure,
        }:
            yield outcome
            return
        if type(outcome) is not JobFeedPage:
            raise JobFeedError("invalid_page_outcome")
        _validate_page_for_scan(
            outcome,
            generation=generation,
            has_provider_execution_attempt=has_provider_execution_attempt,
            page_limit=page_limit,
            previous_last_key=previous_last_key,
        )

        for job in outcome.jobs:
            not_after = generation.scope.not_after
            if not_after is not None and job.created_at >= not_after:
                continue
            if run_generation_admits(generation, created_at=job.created_at):
                yield job
                continue
            # The feed is strictly descending, so every later Job is older too.
            yield JobFeedExhausted()
            return

        if outcome.next_cursor is None:
            yield JobFeedExhausted()
            return
        cursor = outcome.next_cursor
        previous_last_key = _job_feed_order_key(outcome.jobs[-1])

    # Every terminal page returned above, so consuming the loop necessarily
    # leaves an undiscovered continuation rather than proving an empty feed.
    yield JobFeedPageBudgetReached(
        has_provider_execution_attempt=has_provider_execution_attempt
    )


def render_job_feed_query(
    *,
    analysis_kind_ref: str,
    has_provider_execution_attempt: bool,
    limit: int,
    cursor: str | None = None,
) -> bytes:
    """Render the sole signed query spelling used for one feed delivery."""

    _require_analysis_kind_ref(analysis_kind_ref)
    _require_has_provider_execution_attempt(has_provider_execution_attempt)
    _require_limit(limit)
    _require_optional_cursor(cursor)
    fields = [
        ("analysis_kind_ref", analysis_kind_ref),
        (
            "has_provider_execution_attempt",
            "true" if has_provider_execution_attempt else "false",
        ),
        ("limit", str(limit)),
    ]
    if cursor is not None:
        fields.append(("cursor", cursor))
    # Every admitted field already has an ASCII grammar with no query
    # delimiters, so the canonical target needs no second encoding policy.
    query = "&".join(f"{name}={value}" for name, value in fields).encode("ascii")
    if len(query) > MAX_JOB_FEED_QUERY_BYTES:
        raise JobFeedError("query_too_large")
    return query


def parse_job_feed_page(
    response_bytes: bytes,
    *,
    analysis_kind_ref: str,
    has_provider_execution_attempt: bool,
    limit: int,
) -> JobFeedPage:
    """Parse and bind one complete canonical page before scan policy sees it."""

    _require_analysis_kind_ref(analysis_kind_ref)
    _require_has_provider_execution_attempt(has_provider_execution_attempt)
    _require_limit(limit)
    if type(response_bytes) is not bytes:
        raise JobFeedError("response_type")
    if len(response_bytes) > MAX_JOB_FEED_RESPONSE_BYTES:
        raise JobFeedError("response_too_large")
    try:
        document = parse_canonical_json_bytes(response_bytes)
    except CanonicalJsonDecodeError:
        raise JobFeedError("invalid_response_json") from None
    if type(document) is not dict or set(document) != _PAGE_FIELDS:
        raise JobFeedError("invalid_response_shape")
    if document["schema_id"] != JOBS_LIST_RESPONSE_SCHEMA_ID:
        raise JobFeedError("wrong_response_schema_id")
    if document["analysis_kind_ref"] != analysis_kind_ref:
        raise JobFeedError("analysis_kind_ref_mismatch")
    if (
        type(document["has_provider_execution_attempt"]) is not bool
        or document["has_provider_execution_attempt"]
        is not has_provider_execution_attempt
    ):
        raise JobFeedError("has_provider_execution_attempt_mismatch")

    raw_jobs = document["jobs"]
    if type(raw_jobs) is not list:
        raise JobFeedError("invalid_jobs")
    if len(raw_jobs) > limit or len(raw_jobs) > MAX_JOB_FEED_PAGE_ITEMS:
        raise JobFeedError("too_many_jobs")
    jobs = tuple(
        _parse_job(item, analysis_kind_ref=analysis_kind_ref) for item in raw_jobs
    )
    next_cursor = document["next_cursor"]
    _require_optional_cursor(next_cursor)
    # A continuation is useful only if it can form the next exact signed target.
    if next_cursor is not None:
        render_job_feed_query(
            analysis_kind_ref=analysis_kind_ref,
            has_provider_execution_attempt=has_provider_execution_attempt,
            limit=limit,
            cursor=next_cursor,
        )
    return JobFeedPage(
        has_provider_execution_attempt=has_provider_execution_attempt,
        jobs=jobs,
        next_cursor=next_cursor,
    )


def _parse_job(value: object, *, analysis_kind_ref: str) -> SelectedJob:
    if type(value) is not dict or set(value) != _ITEM_FIELDS:
        raise JobFeedError("invalid_job_shape")
    if value["analysis_kind_ref"] != analysis_kind_ref:
        raise JobFeedError("job_analysis_kind_ref_mismatch")
    created_at = _parse_created_at(value["created_at"])
    try:
        input_facts = AdmittedFeedInputFacts(
            job_ref=value["job_ref"],
            input_schema_id=value["input_schema_id"],
            input_fingerprint=value["input_fingerprint"],
            input_byte_length=value["input_byte_length"],
        )
    except JobInputError as exc:
        # These reasons are the owning value's closed, data-free vocabulary;
        # retaining them keeps protocol drift diagnosable without echoing input.
        raise JobFeedError(exc.reason) from None
    return SelectedJob(
        input_facts=input_facts,
        analysis_kind_ref=analysis_kind_ref,
        created_at=created_at,
    )


def _parse_created_at(value: object) -> datetime:
    parsed = parse_api_utc_timestamp(value)
    if parsed is None:
        raise JobFeedError("invalid_created_at") from None
    return parsed


def _jobs_follow_feed_order(jobs: tuple[SelectedJob, ...]) -> bool:
    return all(
        _job_feed_order_key_precedes(
            previous=_job_feed_order_key(previous),
            current=_job_feed_order_key(current),
        )
        for previous, current in zip(jobs, jobs[1:], strict=False)
    )


def _validate_page_for_scan(
    page: JobFeedPage,
    *,
    generation: RunGenerationIdentity,
    has_provider_execution_attempt: bool,
    page_limit: int,
    previous_last_key: _JobFeedOrderKey | None,
) -> None:
    # The protocol promises parsed pages. Rechecking the few request-bound
    # invariants here keeps traversal correct for every structural adapter,
    # including fakes, without duplicating the wire parser.
    if len(page.jobs) > page_limit:
        raise JobFeedError("too_many_jobs")
    if page.has_provider_execution_attempt is not has_provider_execution_attempt:
        raise JobFeedError("has_provider_execution_attempt_mismatch")
    if any(
        job.analysis_kind_ref != generation.analysis_kind_ref
        for job in page.jobs
    ):
        raise JobFeedError("job_analysis_kind_ref_mismatch")
    if (
        previous_last_key is not None
        and page.jobs
        and not _job_feed_order_key_precedes(
            previous=previous_last_key,
            current=_job_feed_order_key(page.jobs[0]),
        )
    ):
        raise JobFeedError("invalid_job_order")
    if page.next_cursor is not None:
        render_job_feed_query(
            analysis_kind_ref=generation.analysis_kind_ref,
            has_provider_execution_attempt=has_provider_execution_attempt,
            limit=page_limit,
            cursor=page.next_cursor,
        )


def _job_feed_order_key(job: SelectedJob) -> _JobFeedOrderKey:
    return (job.created_at, job.input_facts.job_ref)


def _job_feed_order_key_precedes(
    *,
    previous: _JobFeedOrderKey,
    current: _JobFeedOrderKey,
) -> bool:
    previous_created_at, previous_job_ref = previous
    current_created_at, current_job_ref = current
    if previous_created_at != current_created_at:
        return previous_created_at > current_created_at
    return previous_job_ref < current_job_ref


def _require_analysis_kind_ref(value: object) -> None:
    if not is_analysis_kind_ref(value):
        raise JobFeedError("invalid_analysis_kind_ref")


def _require_has_provider_execution_attempt(value: object) -> None:
    if type(value) is not bool:
        raise JobFeedError("invalid_has_provider_execution_attempt")


def _require_limit(value: object) -> None:
    if type(value) is not int or value < 1 or value > MAX_JOB_FEED_PAGE_ITEMS:
        raise JobFeedError("invalid_limit")


def _require_optional_cursor(value: object) -> None:
    if value is None:
        return
    if type(value) is not str or not value or _CURSOR.fullmatch(value) is None:
        raise JobFeedError("invalid_cursor")
