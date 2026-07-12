"""Deterministic identity for one provider execution attempt."""

from __future__ import annotations

from hashlib import sha256
import re

from magnet_provider.canonical_json import canonical_json_bytes


# Server A deliberately treats resource kinds as an extensible namespace. Keep
# its envelope here without freezing today's kinds into provider identity.
_RESOURCE_REF = re.compile(r"[a-z][a-z0-9_]*:[A-Za-z0-9_.-]+", re.ASCII)
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_DOMAIN = b"magnet.e01.provider_attempt.v1\0"
_KEY_PREFIX = "magnet-e01.v1:"

# Upstream stores resource refs as unbounded text. This provider-owned ceiling
# bounds identity work and retained state without borrowing a transport-body
# limit whose ownership and accounting differ.
MAX_IDENTITY_RESOURCE_REF_BYTES = 1024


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

    _require_resource_ref("provider_ref", provider_ref)
    _require_fingerprint("run_generation_fingerprint", run_generation_fingerprint)
    _require_resource_ref("job_ref", job_ref)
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


def _require_resource_ref(name: str, value: object) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if len(value) > MAX_IDENTITY_RESOURCE_REF_BYTES or _RESOURCE_REF.fullmatch(value) is None:
        # The grammar is ASCII-only, so character and encoded-byte bounds are
        # identical. Never echo a potentially sensitive caller-owned ref.
        raise ValueError(
            f"{name} must be an ASCII resource ref of at most "
            f"{MAX_IDENTITY_RESOURCE_REF_BYTES} bytes"
        )


def _require_fingerprint(name: str, value: object) -> None:
    if type(value) is not str:
        raise TypeError(f"{name} must be an exact str")
    if _FINGERPRINT.fullmatch(value) is None:
        raise ValueError(f"{name} must be lowercase sha256:<64 hex>")
