"""Project scientific policy examples through synthetic shared socket grants."""

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from provider_core.validation.upstream.nmr.v1.credential import ProviderCredential
from provider_core.shared_grants import SharedGrants

from magnet_provider.deployment_inputs import runtime_policy_bytes


CREDENTIAL = ProviderCredential(
    profile="run", provider_ref="provider:fixture", credential_ref="credential:fixture-ed25519",
    private_key=Ed25519PrivateKey.from_private_bytes(bytes(32)),
)
_API = {
    "origin": "https://api.example.test", "profile": "run", "topology": "dev-local",
    "provider_ref": "provider:fixture", "exchange_seconds": 17, "retirement_seconds": 3,
}


def runtime_policy_for_example(raw):
    raw = raw.replace(b'replace-with-shared-delivery-project', b'fixture-delivery').replace(
        b'socket_group_id = 1', b'socket_group_id = 65531'
    )
    return runtime_policy_bytes(raw, _API, CREDENTIAL, SharedGrants("fixture-delivery", 65531))
