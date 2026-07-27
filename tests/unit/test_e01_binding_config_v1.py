"""Pin the independent E01 provider-binding configuration document."""

from __future__ import annotations

import unittest

from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    parse_e01_binding_config_v1,
)


_VALID = b"""\
schema_id = "magnet.provider.binding.e01.config.v1"

[runner]
startup_timeout_seconds = 45
request_timeout_seconds = 300

[interpreter]
request_timeout_seconds = 25
turn_timeout_seconds = 60
interpretation_timeout_seconds = 240
"""


class E01BindingConfigV1Tests(unittest.TestCase):
    def test_parses_the_exact_typed_policy(self) -> None:
        config = parse_e01_binding_config_v1(_VALID)

        self.assertEqual(config.runner.startup_timeout_seconds, 45)
        self.assertEqual(config.runner.request_timeout_seconds, 300)
        self.assertEqual(config.interpreter.call_policy.request_timeout_seconds, 25)
        self.assertEqual(config.interpreter.call_policy.turn_timeout_seconds, 60)
        self.assertEqual(config.interpreter.interpretation_timeout_seconds, 240)

    def test_rejects_wrong_schema_and_closed_shape_drift(self) -> None:
        cases = (
            _VALID.replace(b"config.v1", b"config.v2"),
            _VALID + b"unknown = true\n",
            _VALID.replace(b"request_timeout_seconds = 300\n", b""),
        )
        for raw in cases:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_e01_binding_config_v1(raw)

    def test_normalizes_invalid_policy_without_rendering_values(self) -> None:
        raw = _VALID.replace(
            b"turn_timeout_seconds = 60",
            b"turn_timeout_seconds = 25",
        )

        with self.assertRaises(ValueError) as raised:
            parse_e01_binding_config_v1(raw)

        self.assertEqual(
            str(raised.exception),
            "E01 binding configuration policy is invalid",
        )


if __name__ == "__main__":
    unittest.main()
