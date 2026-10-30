"""The frozen API route must reach the transport settings used at startup."""

from types import SimpleNamespace
import unittest

from magnet_provider.provider_process import _load_server_https_settings


class ProviderApiRouteSettingsTests(unittest.TestCase):
    def test_frozen_socket_is_used_with_the_selected_tls_and_timeouts(self):
        config = SimpleNamespace(
            server_a_http_io_timeout_seconds=30,
            server_a_retirement_seconds=3,
            server_a_tls_ca_certificate_path=None,
            server_a_proxy_socket="/run/provider-api/proxy.sock",
        )

        settings, ca_bytes = _load_server_https_settings(config)

        self.assertEqual(settings.proxy_socket, config.server_a_proxy_socket)
        self.assertEqual(settings.exchange_seconds, 30)
        self.assertEqual(settings.retirement_seconds, 3)
        self.assertTrue(settings.trust.check_hostname)
        self.assertIsNone(ca_bytes)


if __name__ == "__main__":
    unittest.main()
