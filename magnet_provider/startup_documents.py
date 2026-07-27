"""Parse the provider's private signing-credential document."""

from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_der_public_key,
    load_pem_private_key,
)

from magnet_provider.canonical_json import (
    CanonicalJsonDecodeError,
    parse_canonical_json_bytes,
)


PROVIDER_SIGNING_CREDENTIAL_MAX_BYTES = 16 * 1024
_CREDENTIAL_SCHEMA_ID = "nmr.provider.private_signing_credential.v1"
_CREDENTIAL_BINDINGS = frozenset(
    {
        ("dev", "provider:dev", "credential:dev-dev-ed25519"),
        ("dev-local", "provider:dev", "credential:dev-local-dev-ed25519"),
        ("run", "provider:fw-a", "credential:run-fw-a-ed25519"),
        ("run", "provider:proart-a", "credential:run-proart-a-ed25519"),
    }
)
_CREDENTIAL_FIELDS = frozenset(
    {
        "schema_id",
        "profile",
        "principal_ref",
        "credential_ref",
        "algorithm",
        "public_key_spki_der_b64",
        "private_key_pkcs8_pem",
    }
)


@dataclass(frozen=True, slots=True)
class ProviderSigningCredential:
    profile: str
    provider_ref: str
    credential_ref: str
    private_key: Ed25519PrivateKey


def parse_provider_signing_credential(raw: bytes) -> ProviderSigningCredential:
    """Return identity and private key only after cryptographic coherence."""

    if type(raw) is not bytes:
        raise ValueError("signing credential must be bytes")
    if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
        raise ValueError("signing credential must end with one newline")
    try:
        document = parse_canonical_json_bytes(raw[:-1])
    except CanonicalJsonDecodeError:
        raise ValueError("signing credential is not canonical JSON") from None
    if type(document) is not dict or set(document) != _CREDENTIAL_FIELDS:
        raise ValueError("signing credential has an invalid shape")
    profile = document["profile"]
    provider_ref = document["principal_ref"]
    credential_ref = document["credential_ref"]
    if any(
        type(value) is not str
        for value in (profile, provider_ref, credential_ref)
    ):
        raise ValueError("signing credential identity has an invalid type")
    binding = (profile, provider_ref, credential_ref)
    if (
        document["schema_id"] != _CREDENTIAL_SCHEMA_ID
        or document["algorithm"] != "ed25519"
        or binding not in _CREDENTIAL_BINDINGS
    ):
        raise ValueError("signing credential identity is not supported")
    encoded_public_key = document["public_key_spki_der_b64"]
    private_key_text = document["private_key_pkcs8_pem"]
    if type(encoded_public_key) is not str or type(private_key_text) is not str:
        raise ValueError("signing credential key material has an invalid type")
    try:
        public_der = b64decode(encoded_public_key, validate=True)
        if b64encode(public_der).decode("ascii") != encoded_public_key:
            raise ValueError
        public_key = load_der_public_key(public_der)
        private_key = load_pem_private_key(
            private_key_text.encode("ascii"),
            password=None,
        )
    except (TypeError, UnicodeError, UnsupportedAlgorithm, ValueError):
        raise ValueError("signing credential key material is invalid") from None
    if not isinstance(public_key, Ed25519PublicKey) or not isinstance(
        private_key,
        Ed25519PrivateKey,
    ):
        raise ValueError("signing credential must contain Ed25519 keys")
    if private_key.public_key().public_bytes(
        Encoding.DER,
        PublicFormat.SubjectPublicKeyInfo,
    ) != public_der:
        raise ValueError("signing credential keys do not match")
    return ProviderSigningCredential(
        profile=profile,
        provider_ref=provider_ref,
        credential_ref=credential_ref,
        private_key=private_key,
    )
