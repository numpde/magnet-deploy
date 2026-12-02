"""Prove this client is accepted by the pinned nmr-api-v1 signature parser."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
from hashlib import sha256
import importlib
from pathlib import Path
import sys
from types import ModuleType

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from provider_core.adapters.nmr.v1.attempt_request import progress_body
from provider_core.adapters.nmr.v1.signing import SigningIdentity, signed_request


_CREATED = 1_700_000_000
_CREDENTIAL_REF = "credential:provider:nmr-core"


def _load_pinned_parser(source_root: Path) -> tuple[type[object], object]:
    """Load only the private parser modules without running package catalogs."""

    package_paths = {
        "nmr_api": source_root / "nmr_api",
        "nmr_api.security": source_root / "nmr_api/security",
        "nmr_api.security.authentication": (
            source_root / "nmr_api/security/authentication"
        ),
    }
    for name, path in package_paths.items():
        if not path.is_dir():
            raise ValueError(f"pinned parser package is absent: {name}")
        package = ModuleType(name)
        package.__path__ = [str(path)]
        sys.modules[name] = package

    types = importlib.import_module(
        "nmr_api.security.authentication._rfc9421_types"
    )
    profile = importlib.import_module(
        "nmr_api.security.authentication._rfc9421_profile"
    )
    return types.RequestSignatureInput, profile.parse_request_signature


async def verify(source_root: Path) -> None:
    request_input_type, parse_request_signature = _load_pinned_parser(source_root)
    private_key = Ed25519PrivateKey.generate()
    identity = SigningIdentity("https://NMR.EXAMPLE:8443", _CREDENTIAL_REF, private_key)
    path = "/provider/v1/execution-attempts/execution_attempt:sha256:" + "1" * 64
    captured = (
        signed_request(identity, method="GET", path=path, query=b"", body=None,
                       created=_CREATED, nonce=b"0123456789abcdef"),
        signed_request(identity, method="PUT", path=path + "/progress", query=b"",
                       body=progress_body("running", None), created=_CREATED, nonce=b"0123456789abcdef"),
    )
    for request in captured:
        requires_digest = request.method == "PUT"
        expected_digest = (
            sha256(request.content).digest() if requires_digest else None
        )
        raw_path, separator, query = request.url.raw_path.partition(b"?")
        signature_input = request_input_type(
            method=request.method,
            scheme=request.url.scheme,
            authority=request.headers["host"],
            raw_path=raw_path,
            query_string=query if separator else b"",
            headers=tuple(request.headers.raw),
            requires_content_digest=requires_digest,
            request_id="request:interop",
        )
        parsed = parse_request_signature(
            signature_input,
            datetime.fromtimestamp(_CREATED, UTC),
        )
        private_key.public_key().verify(parsed.signature, parsed.signature_base)
        if parsed.keyid != _CREDENTIAL_REF:
            raise AssertionError("pinned parser changed the signed key id")
        if parsed.content_digest_sha256 != expected_digest:
            raise AssertionError("pinned parser changed Content-Digest semantics")

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, type=Path)
    args = parser.parse_args()
    asyncio.run(verify(args.source))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
