"""Prove the embedded fixture's closed binding-document contract."""

from pathlib import Path
import unittest

from magnet_provider_bindings.embedded_fixture.binding_config_v1 import (
    EmbeddedFixtureBindingConfig,
    MAXIMUM_DOCUMENT_BYTES,
    parse_embedded_fixture_binding_config_v1,
)


_EXAMPLE = Path(
    "/reviewed-root/models/embedded_fixture/provider/"
    "embedded_fixture.toml.example"
)


class EmbeddedFixtureBindingConfigTests(unittest.TestCase):
    def test_parses_the_reviewed_example(self) -> None:
        self.assertEqual(
            parse_embedded_fixture_binding_config_v1(_EXAMPLE.read_bytes()),
            EmbeddedFixtureBindingConfig("embedded fixture result"),
        )

    def test_rejects_wrong_shape_schema_type_and_bounds(self) -> None:
        cases = (
            b'result_text = "value"\n',
            b'schema_id = "wrong"\nresult_text = "value"\n',
            b'schema_id = "magnet.provider.binding.embedded_fixture.config.v1"\n'
            b'result_text = 1\n',
            b'schema_id = "magnet.provider.binding.embedded_fixture.config.v1"\n'
            b'result_text = ""\n',
            b'schema_id = "magnet.provider.binding.embedded_fixture.config.v1"\n'
            b'result_text = "value"\nextra = true\n',
            b"x" * (MAXIMUM_DOCUMENT_BYTES + 1),
        )
        for raw in cases:
            with self.subTest(raw=raw[:80]):
                with self.assertRaises(ValueError):
                    parse_embedded_fixture_binding_config_v1(raw)


if __name__ == "__main__":
    unittest.main()
