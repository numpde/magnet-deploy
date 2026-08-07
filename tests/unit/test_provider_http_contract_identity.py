"""Prove the concrete Server A adapter exposes its static contract identity."""

from __future__ import annotations

import unittest
from unittest.mock import Mock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import httpx

from magnet_provider.provider_http import ProviderHttpClient, ProviderHttpProfile
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID


class ProviderHttpContractIdentityTests(unittest.TestCase):
    def test_adapter_contract_identity_is_distinct_from_destination_origin(self) -> None:
        profile = ProviderHttpProfile(
            origin="https://api.example.test",
            credential_ref="credential:provider:test",
            private_key=Ed25519PrivateKey.generate(),
            http_io_timeout_seconds=1.0,
        )
        client = ProviderHttpClient(
            http_client=Mock(spec=httpx.AsyncClient),
            profile=profile,
            clock=lambda: 0,
        )

        self.assertEqual(client.contract_id, PROVIDER_HTTP_CONTRACT_ID)
        self.assertEqual(client.origin, "https://api.example.test")
        self.assertNotEqual(client.contract_id, client.origin)


if __name__ == "__main__":
    unittest.main()
