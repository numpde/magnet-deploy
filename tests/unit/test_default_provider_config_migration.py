"""Prove one deterministic, resource-free default-product migration bundle."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import patch

from magnet_provider.process_config_v1_2 import decode_provider_policy_v1_2
from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    parse_e01_binding_config_v1,
)
from magnet_provider_products.default.config_migration import (
    render_default_config_migration,
)
from magnet_provider_products.default.config_v1 import decode_default_config_v1


_V1 = Path("/reviewed-root/config/provider.toml.example").read_bytes()
_EXPECTED_PROCESS = b'''\
schema_id = "magnet.provider.process.config.v1-2"
product_id = "default"

[server_a]
origin = "https://api.example.test"
http_io_timeout_seconds = 30.0

[shutdown]
drain_timeout_seconds = 330.0

[capabilities."e01"]
operational_poll_interval_seconds = 5.0

[capabilities."e01".run_generation]
id = "replace-with-release-generation"
not_before = 2026-07-17T00:00:00Z

[capabilities."e01".feed]
page_size = 50
maximum_pages = 20

[capabilities."e01".attempt_observation]
maximum_gap_seconds = 45.0

[capabilities."e01".analysis_unavailable]
initial_retry_interval_seconds = 5.0
maximum_retry_interval_seconds = 60.0
'''
_EXPECTED_E01 = b'''\
schema_id = "magnet.provider.binding.e01.config.v1"

[runner]
startup_timeout_seconds = 45.0
request_timeout_seconds = 300.0

[interpreter]
request_timeout_seconds = 25.0
turn_timeout_seconds = 60.0
interpretation_timeout_seconds = 240.0
'''


def _render(raw: bytes = _V1):
    return render_default_config_migration(
        raw,
        maximum_shutdown_drain_seconds=330,
    )


class DefaultProviderConfigMigrationTests(unittest.TestCase):
    def test_bundle_round_trips_every_legacy_policy_fact(self) -> None:
        source = decode_default_config_v1(
            _V1, maximum_shutdown_drain_seconds=330
        )
        bundle = _render()
        process = decode_provider_policy_v1_2(
            bundle.process_document,
            expected_product_id="default",
            expected_capability_keys=("e01",),
        )

        self.assertEqual(process.shared, source.shared)
        self.assertEqual(process.lanes, (("e01", source.lane),))
        self.assertEqual(
            parse_e01_binding_config_v1(bundle.e01_document),
            source.e01_binding,
        )
        self.assertEqual(bundle.source_id, f"sha256:{sha256(_V1).hexdigest()}")
        self.assertEqual(bundle.process_document, _EXPECTED_PROCESS)
        self.assertEqual(bundle.e01_document, _EXPECTED_E01)
        self.assertEqual(bundle, _render())

    def test_bundle_preserves_optional_trust_and_generation_bound(self) -> None:
        raw = _V1.replace(
            b'# tls_ca_certificate_path = "/run/config/magnet-provider/server-a-ca.crt"',
            b'tls_ca_certificate_path = "/run/config/magnet-provider/server-a-ca.crt"',
        ).replace(
            b"# not_after = 2026-08-17T00:00:00Z",
            b"not_after = 2026-08-17T00:00:00Z",
        )
        process = decode_provider_policy_v1_2(
            _render(raw).process_document,
            expected_product_id="default",
            expected_capability_keys=("e01",),
        )

        self.assertIsNotNone(process.shared.server_a_tls_ca_certificate_path)
        self.assertIsNotNone(process.lanes[0][1].not_after)

    def test_bundle_preserves_scalar_unicode_in_trust_paths(self) -> None:
        for suffix in ("😀-ca.crt", "\x7f-ca.crt"):
            path = f"/run/config/magnet-provider/{suffix}"
            raw = _with_trust_path(path)
            process = decode_provider_policy_v1_2(
                _render(raw).process_document,
                expected_product_id="default",
                expected_capability_keys=("e01",),
            )

            self.assertEqual(str(process.shared.server_a_tls_ca_certificate_path), path)

    def test_render_is_resource_free_and_rejects_nonlegacy_input(self) -> None:
        forbidden = (
            patch("builtins.open", side_effect=AssertionError("read source")),
            patch("os.open", side_effect=AssertionError("opened output")),
            patch("httpx.AsyncClient", side_effect=AssertionError("opened client")),
        )
        with forbidden[0], forbidden[1], forbidden[2]:
            self.assertEqual(_render(), _render())
            with self.assertRaisesRegex(ValueError, "schema_id"):
                _render(_V1.replace(b"config.v1", b"config.v1-2"))


def _with_trust_path(path: str) -> bytes:
    source_value = path.replace("\x7f", "\\u007f")
    return _V1.replace(
        b'# tls_ca_certificate_path = "/run/config/magnet-provider/server-a-ca.crt"',
        f'tls_ca_certificate_path = "{source_value}"'.encode(),
    )


if __name__ == "__main__":
    unittest.main()
