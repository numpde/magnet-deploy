"""Deterministic identity and admission scope for one provider run generation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import re

from magnet_provider.analysis_kind_ref import is_analysis_kind_ref
from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.resource_ref import is_provider_ref


MAX_GENERATION_ID_BYTES = 64
_DOMAIN = b"magnet.run_generation.v1\0"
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
        _validate_window(self)


@dataclass(frozen=True, slots=True)
class RunGenerationIdentity:
    """Principal- and scope-bound identity for one deliberate run."""

    provider_ref: str
    analysis_kind_ref: str
    generation_id: str
    scope: CreatedAtWindow

    def __post_init__(self) -> None:
        _validate_identity(self)


def run_generation_fingerprint(identity: RunGenerationIdentity) -> str:
    """Return the stable SHA-256 identity of one explicit run authority.

    Job, retry, process, transport, and credential facts are absent by design.
    They must not create a new generation or silently expand its admission scope.
    """

    if type(identity) is not RunGenerationIdentity:
        raise TypeError("identity must be an exact RunGenerationIdentity")
    return _fingerprint(identity)


def _fingerprint(identity: RunGenerationIdentity) -> str:
    material = {
        "v": 1,
        "provider_ref": identity.provider_ref,
        "analysis_kind_ref": identity.analysis_kind_ref,
        "generation_id": identity.generation_id,
        "scope": {
            "kind": "created_at_window",
            "not_before": _render_utc(identity.scope.not_before),
            "not_after": (
                None
                if identity.scope.not_after is None
                else _render_utc(identity.scope.not_after)
            ),
        },
    }
    return "sha256:" + sha256(_DOMAIN + canonical_json_bytes(material)).hexdigest()


def run_generation_admits(
    identity: RunGenerationIdentity,
    *,
    created_at: datetime,
) -> bool:
    """Return whether one Job creation time falls inside this run's scope."""

    if type(identity) is not RunGenerationIdentity:
        raise TypeError("identity must be an exact RunGenerationIdentity")
    _require_utc_datetime("created_at", created_at)
    return (
        identity.scope.not_before <= created_at
        and (
            identity.scope.not_after is None
            or created_at < identity.scope.not_after
        )
    )


def require_generation_id(value: object) -> str:
    """Return one generation ID after applying the shared identity contract."""

    if type(value) is not str:
        raise TypeError("generation_id must be an exact str")
    if (
        len(value) > MAX_GENERATION_ID_BYTES
        or _GENERATION_ID.fullmatch(value) is None
    ):
        raise ValueError(
            "generation_id must be 1-64 lowercase ASCII letters, digits, "
            "dot, underscore, or hyphen, with alphanumeric ends"
        )
    return value


def _validate_identity(value: object) -> None:
    if type(value) is not RunGenerationIdentity:
        raise TypeError("identity must be an exact RunGenerationIdentity")
    provider_ref = value.provider_ref
    analysis_kind_ref = value.analysis_kind_ref
    if type(value.scope) is not CreatedAtWindow:
        raise TypeError("scope must be an exact CreatedAtWindow")

    if type(provider_ref) is not str:
        raise TypeError("provider_ref must be an exact str")
    if not is_provider_ref(provider_ref):
        raise ValueError("provider_ref must be a bounded provider ref")
    _require_analysis_kind_ref(analysis_kind_ref)
    require_generation_id(value.generation_id)


def _validate_window(value: object) -> None:
    if type(value) is not CreatedAtWindow:
        raise TypeError("scope must be an exact CreatedAtWindow")
    not_before = value.not_before
    not_after = value.not_after
    _require_utc_datetime("not_before", not_before)
    if not_after is not None:
        _require_utc_datetime("not_after", not_after)
        if not_after <= not_before:
            raise ValueError("not_after must be later than not_before")


def _require_analysis_kind_ref(value: object) -> None:
    if type(value) is not str:
        raise TypeError("analysis_kind_ref must be an exact str")
    if not is_analysis_kind_ref(value):
        raise ValueError("analysis_kind_ref must be a bounded lower-snake key")


def _require_utc_datetime(name: str, value: object) -> None:
    # Requiring the standard UTC singleton avoids invoking caller-defined tzinfo
    # methods while identity or admission decisions are being made.
    if type(value) is not datetime or value.tzinfo is not UTC:
        raise TypeError(f"{name} must be an exact datetime with UTC tzinfo")


def _render_utc(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")
