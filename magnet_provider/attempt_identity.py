"""Deterministic identity for one provider execution attempt."""

from __future__ import annotations

from hashlib import sha256
import re

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.protocol_values import is_sha256_fingerprint
from magnet_provider.resource_ref import is_job_ref, is_provider_ref


_PROVIDER_ATTEMPT_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)
_DOMAIN = b"magnet.provider_attempt.v1\0"
_KEY_PREFIX = "magnet-provider.v1:"


def is_bounded_provider_attempt_key(value: object) -> bool:
    """Return whether an exact string fits Server A's attempt-key contract."""

    return type(value) is str and _PROVIDER_ATTEMPT_KEY.fullmatch(value) is not None


def provider_attempt_key(
    *,
    provider_ref: str,
    run_generation_fingerprint: str,
    job_ref: str,
    input_fingerprint: str,
) -> str:
    """Derive the stable idempotency key for exactly one identity tuple.

    Operational facts are intentionally absent: retries, clocks, processes,
    GPUs, and external request ids must not manufacture a second attempt.
    """

    _require_provider_ref(provider_ref)
    _require_fingerprint("run_generation_fingerprint", run_generation_fingerprint)
    _require_job_ref(job_ref)
    _require_fingerprint("input_fingerprint", input_fingerprint)

    material = canonical_json_bytes(
        {
            "v": 1,
            "provider_ref": provider_ref,
            "run_generation_fingerprint": run_generation_fingerprint,
            "job_ref": job_ref,
            "input_fingerprint": input_fingerprint,
        }
    )
    return _KEY_PREFIX + sha256(_DOMAIN + material).hexdigest()


def _require_provider_ref(value: object) -> None:
    if type(value) is not str:
        raise TypeError("provider_ref must be an exact str")
    if not is_provider_ref(value):
        raise ValueError("provider_ref must be a bounded provider ref")


def _require_job_ref(value: object) -> None:
    if type(value) is not str:
        raise TypeError("job_ref must be an exact str")
    if not is_job_ref(value):
        raise ValueError("job_ref must be a bounded job ref")


def _require_fingerprint(name: str, value: object) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if not is_sha256_fingerprint(value):
        raise ValueError(f"{name} must be lowercase sha256:<64 hex>")
