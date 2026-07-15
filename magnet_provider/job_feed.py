"""Exact query and response values for Server A provider Job discovery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import re
from urllib.parse import quote

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)
from magnet_provider.controller import SelectedJob
from magnet_provider.job_input import AdmittedFeedInputFacts, JobInputError
from magnet_provider.run_generation import MAX_ANALYSIS_KIND_REF_BYTES


JOBS_LIST_RESPONSE_SCHEMA_ID = "nmr.provider.jobs.list.response.v1"
# These upstream facts are bound to the generated operation and route facts by
# test_protocol_projection.py.
MAX_JOB_FEED_PAGE_ITEMS = 100
MAX_JOB_FEED_QUERY_BYTES = 2_048
# nmr-api-v1 does not publish a success-body limit. This local compatibility
# ceiling bounds buffering while admitting the complete supported page shape.
MAX_JOB_FEED_RESPONSE_BYTES = 512 * 1_024

_CURSOR = re.compile(
    r"(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-]{2}|[A-Za-z0-9_-]{3})?",
    re.ASCII,
)
_SERVER_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{6})?Z",
    re.ASCII,
)
_PAGE_FIELDS = {"analysis_kind_ref", "jobs", "next_cursor", "schema_id"}
_ITEM_FIELDS = {
    "analysis_kind_ref",
    "created_at",
    "input_byte_length",
    "input_fingerprint",
    "input_schema_id",
    "job_ref",
}


class JobFeedError(ValueError):
    """A local query or untrusted Job-feed page violates its exact contract."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"provider Job feed rejected: {reason}")


@dataclass(frozen=True, slots=True)
class JobFeedPage:
    jobs: tuple[SelectedJob, ...]
    next_cursor: str | None

    def __post_init__(self) -> None:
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


def render_job_feed_query(
    *,
    analysis_kind_ref: str,
    limit: int,
    cursor: str | None = None,
) -> bytes:
    """Render the sole signed query spelling used for one feed delivery."""

    _require_analysis_kind_ref(analysis_kind_ref)
    _require_limit(limit)
    _require_optional_cursor(cursor)
    fields = [
        ("analysis_kind_ref", analysis_kind_ref),
        ("limit", str(limit)),
    ]
    if cursor is not None:
        fields.append(("cursor", cursor))
    try:
        query = "&".join(
            f"{name}={quote(value, safe='', encoding='utf-8', errors='strict')}"
            for name, value in fields
        ).encode("ascii")
    except (UnicodeEncodeError, UnicodeDecodeError):
        raise JobFeedError("invalid_analysis_kind_ref") from None
    if len(query) > MAX_JOB_FEED_QUERY_BYTES:
        raise JobFeedError("query_too_large")
    return query


def parse_job_feed_page(
    response_bytes: bytes,
    *,
    analysis_kind_ref: str,
    limit: int,
) -> JobFeedPage:
    """Parse and bind one complete canonical page before scan policy sees it."""

    _require_analysis_kind_ref(analysis_kind_ref)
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
            limit=limit,
            cursor=next_cursor,
        )
    return JobFeedPage(jobs=jobs, next_cursor=next_cursor)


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
    if type(value) is not str or _SERVER_UTC_TIMESTAMP.fullmatch(value) is None:
        raise JobFeedError("invalid_created_at")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise JobFeedError("invalid_created_at") from None
    if type(parsed) is not datetime or parsed.tzinfo is not UTC:
        raise JobFeedError("invalid_created_at")
    return parsed


def _jobs_follow_feed_order(jobs: tuple[SelectedJob, ...]) -> bool:
    return all(
        previous.created_at > current.created_at
        or (
            previous.created_at == current.created_at
            and previous.input_facts.job_ref < current.input_facts.job_ref
        )
        for previous, current in zip(jobs, jobs[1:], strict=False)
    )


def _require_analysis_kind_ref(value: object) -> None:
    if type(value) is not str:
        raise JobFeedError("invalid_analysis_kind_ref")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        encoded = b""
    if (
        not encoded
        or len(encoded) > MAX_ANALYSIS_KIND_REF_BYTES
        or value != value.strip()
        or not value.isprintable()
    ):
        raise JobFeedError("invalid_analysis_kind_ref")


def _require_limit(value: object) -> None:
    if type(value) is not int or value < 1 or value > MAX_JOB_FEED_PAGE_ITEMS:
        raise JobFeedError("invalid_limit")


def _require_optional_cursor(value: object) -> None:
    if value is None:
        return
    if type(value) is not str or not value or _CURSOR.fullmatch(value) is None:
        raise JobFeedError("invalid_cursor")
