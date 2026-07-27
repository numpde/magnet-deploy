"""Pin the independent E01 provider-binding configuration document."""

from __future__ import annotations

from pathlib import Path
import unittest

from magnet_provider_bindings.e_01_jvae_nmrexp.binding_config_v1 import (
    parse_e01_binding_config_v1,
)


_VALID = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/provider/e01.toml.example"
).read_bytes()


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

    def test_rejects_giant_durations_at_the_binding_boundary(self) -> None:
        giant = b"1" + b"0" * 400
        fields = (
            b"startup_timeout_seconds = 45",
            b"request_timeout_seconds = 300",
            b"request_timeout_seconds = 25",
            b"turn_timeout_seconds = 60",
            b"interpretation_timeout_seconds = 240",
        )
        for field in fields:
            name = field.partition(b" = ")[0]
            raw = _VALID.replace(field, name + b" = " + giant)
            with self.subTest(field=field), self.assertRaisesRegex(
                ValueError,
                "E01 binding configuration policy is invalid",
            ):
                parse_e01_binding_config_v1(raw)


if __name__ == "__main__":
    unittest.main()
