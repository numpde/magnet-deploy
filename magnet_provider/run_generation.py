"""Deterministic identity and admission scope for one provider run generation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest
import re

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.resource_ref import is_bounded_resource_ref


MAX_ANALYSIS_KIND_REF_BYTES = 1024
MAX_GENERATION_ID_BYTES = 64
_DOMAIN = b"magnet.e01.run_generation.v1\0"
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_GENERATION_ID = re.compile(
    r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?",
    re.ASCII,
)


@dataclass(frozen=True, slots=True)
class CreatedAtWindow:
    """Inclusive lower and exclusive upper Job-created-at boundaries."""

    not_before: datetime
    not_after: datetime | None = None

    def __post_init__(self) -> None:
        _snapshot_window(self)


@dataclass(frozen=True, slots=True)
class RunGenerationIdentity:
    """Principal-, release-, and scope-bound identity for one deliberate run."""

    provider_ref: str
    analysis_kind_ref: str
    provider_release_fingerprint: str
    generation_id: str
    scope: CreatedAtWindow

    def __post_init__(self) -> None:
        _snapshot_identity(self)


@dataclass(frozen=True, slots=True)
class RunGenerationBinding:
    """Primitive authority retained after one identity/admission snapshot."""

    provider_ref: str
    analysis_kind_ref: str
    provider_release_fingerprint: str
    generation_fingerprint: str

    def __post_init__(self) -> None:
        if not is_bounded_resource_ref(self.provider_ref):
            raise ValueError("provider_ref must be a bounded ASCII resource ref")
        _require_analysis_kind_ref(self.analysis_kind_ref)
        _require_fingerprint(
            "provider_release_fingerprint",
            self.provider_release_fingerprint,
        )
        _require_fingerprint("generation_fingerprint", self.generation_fingerprint)


@dataclass(frozen=True, slots=True)
class _RunGenerationSnapshot:
    provider_ref: str
    analysis_kind_ref: str
    provider_release_fingerprint: str
    generation_id: str
    not_before: datetime
    not_after: datetime | None


def run_generation_fingerprint(identity: RunGenerationIdentity) -> str:
    """Return the stable SHA-256 identity of one explicit run authority.

    Job, retry, process, transport, and credential facts are absent by design.
    They must not create a new generation or silently expand its admission scope.
    """

    snapshot = _snapshot_identity(identity)
    return _fingerprint(snapshot)


def _fingerprint(snapshot: _RunGenerationSnapshot) -> str:
    material = {
        "v": 1,
        "provider_ref": snapshot.provider_ref,
        "analysis_kind_ref": snapshot.analysis_kind_ref,
        "provider_release_fingerprint": snapshot.provider_release_fingerprint,
        "generation_id": snapshot.generation_id,
        "scope": {
            "kind": "created_at_window",
            "not_before": _render_utc(snapshot.not_before),
            "not_after": (
                None
                if snapshot.not_after is None
                else _render_utc(snapshot.not_after)
            ),
        },
    }
    return "sha256:" + sha256(_DOMAIN + canonical_json_bytes(material)).hexdigest()


def run_generation_admits(
    identity: RunGenerationIdentity,
    *,
    expected_fingerprint: str,
    created_at: datetime,
) -> bool:
    """Evaluate the created-at window only after binding its current snapshot.

    Recomputing here prevents a valid-but-widened forged scope from drifting
    away from the fingerprint retained by future run authority composition.
    This operation is deliberately synchronous and contains no await boundary.
    """

    return (
        bind_run_generation(
            identity,
            expected_fingerprint=expected_fingerprint,
            created_at=created_at,
        )
        is not None
    )


def bind_run_generation(
    identity: RunGenerationIdentity,
    *,
    expected_fingerprint: str,
    created_at: datetime,
) -> RunGenerationBinding | None:
    """Bind identity and admission once, returning only retained primitives."""

    _require_fingerprint("expected_fingerprint", expected_fingerprint)
    # The same primitive snapshot drives fingerprinting, scope admission, and
    # every fact a controller may retain across later await boundaries.
    snapshot = _snapshot_identity(identity)
    measured = _fingerprint(snapshot)
    if not compare_digest(measured, expected_fingerprint):
        raise ValueError("run generation identity does not match expected fingerprint")
    _require_utc_datetime("created_at", created_at)
    if not (
        snapshot.not_before <= created_at
        and (snapshot.not_after is None or created_at < snapshot.not_after)
    ):
        return None
    return RunGenerationBinding(
        provider_ref=snapshot.provider_ref,
        analysis_kind_ref=snapshot.analysis_kind_ref,
        provider_release_fingerprint=snapshot.provider_release_fingerprint,
        generation_fingerprint=measured,
    )


def _require_fingerprint(name: str, value: object) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if _FINGERPRINT.fullmatch(value) is None:
        raise ValueError(f"{name} must be lowercase sha256:<64 hex>")


def _snapshot_identity(value: object) -> _RunGenerationSnapshot:
    if type(value) is not RunGenerationIdentity:
        raise TypeError("identity must be an exact RunGenerationIdentity")
    provider_ref = value.provider_ref
    analysis_kind_ref = value.analysis_kind_ref
    provider_release_fingerprint = value.provider_release_fingerprint
    generation_id = value.generation_id
    not_before, not_after = _snapshot_window(value.scope)

    if type(provider_ref) is not str:
        raise TypeError("provider_ref must be an exact str")
    if not is_bounded_resource_ref(provider_ref):
        raise ValueError("provider_ref must be a bounded ASCII resource ref")
    _require_analysis_kind_ref(analysis_kind_ref)
    _require_fingerprint(
        "provider_release_fingerprint",
        provider_release_fingerprint,
    )
    if type(generation_id) is not str:
        raise TypeError("generation_id must be an exact str")
    if (
        len(generation_id) > MAX_GENERATION_ID_BYTES
        or _GENERATION_ID.fullmatch(generation_id) is None
    ):
        raise ValueError(
            "generation_id must be 1-64 lowercase ASCII letters, digits, "
            "dot, underscore, or hyphen, with alphanumeric ends"
        )
    return _RunGenerationSnapshot(
        provider_ref=provider_ref,
        analysis_kind_ref=analysis_kind_ref,
        provider_release_fingerprint=provider_release_fingerprint,
        generation_id=generation_id,
        not_before=not_before,
        not_after=not_after,
    )


def _snapshot_window(value: object) -> tuple[datetime, datetime | None]:
    if type(value) is not CreatedAtWindow:
        raise TypeError("scope must be an exact CreatedAtWindow")
    not_before = value.not_before
    not_after = value.not_after
    _require_utc_datetime("not_before", not_before)
    if not_after is not None:
        _require_utc_datetime("not_after", not_after)
        if not_after <= not_before:
            raise ValueError("not_after must be later than not_before")
    return not_before, not_after


def _require_analysis_kind_ref(value: object) -> None:
    if type(value) is not str:
        raise TypeError("analysis_kind_ref must be an exact str")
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
        raise ValueError("analysis_kind_ref must be bounded safe non-empty text")


def _require_utc_datetime(name: str, value: object) -> None:
    # Requiring the standard UTC singleton avoids invoking caller-defined tzinfo
    # methods while identity or admission decisions are being made.
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise TypeError(f"{name} must be an exact datetime with UTC tzinfo")


def _render_utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")
