"""Prove the provider binary names its HTTP contract independently of API Git."""

from __future__ import annotations

from pathlib import Path
import unittest

from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID


PROJECTION_MANIFEST = Path(__file__).resolve().parents[2] / "contracts/upstream/nmr_api_v1/manifest.json"


class ProviderHTTPContractIdentityTests(unittest.TestCase):
    def test_upstream_projection_names_contract_separately_from_source_revision(self) -> None:
        raw = PROJECTION_MANIFEST.read_bytes()

        self.assertTrue(raw.endswith(b"\n"))
        manifest = parse_canonical_json_bytes(raw[:-1])

        self.assertEqual(
            manifest["provider_http_contract_id"],
            PROVIDER_HTTP_CONTRACT_ID,
        )

        self.assertRegex(manifest["source_revision"], r"^[0-9a-f]{40}$")

        self.assertNotEqual(
            manifest["provider_http_contract_id"],
            manifest["source_revision"],
        )


if __name__ == "__main__":
    unittest.main()
