"""Exercise the ordered endpoint documents and their captured credentials."""

import os
from pathlib import Path
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from unittest.mock import patch

from magnet_provider.openai_chat_interpreter import bind_openai_chat_endpoints, load_openai_chat_endpoint_specs


class EndpointConfigTests(unittest.TestCase):
    def _load(self, root):
        return load_openai_chat_endpoint_specs(root)

    def test_filename_order_and_sibling_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for prefix in ("20-second", "10-first"):
                (root / f"{prefix}.toml").write_text(
                    f'url = "https://models.example/v1/chat/completions"\nmodel = "model"\nkey_file = "{prefix}.key"\n'
                )
                (root / f"{prefix}.key").write_text(prefix + "-secret\n")
            endpoints = self._load(root)
            self.assertEqual([item.endpoint.configuration_id for item in endpoints], ["10-first", "20-second"])
            self.assertEqual([item.endpoint.api_key for item in endpoints], ["10-first-secret", "20-second-secret"])
            self.assertNotIn("secret", repr(endpoints))

    def test_linked_key_and_parent_reference_are_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            document = root / "10-first.toml"
            document.write_text('url = "https://models.example/v1/chat/completions"\nmodel = "model"\nkey_file = "key"\n')
            (root / "actual").write_text("secret")
            (root / "key").symlink_to("actual")
            with self.assertRaises(ValueError):
                self._load(root)
            document.write_text('url = "https://models.example/v1/chat/completions"\nmodel = "model"\nkey_file = "../key"\n')
            with self.assertRaises(ValueError):
                self._load(root)

    def test_ambient_tls_key_logging_is_not_admitted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "10-first.toml").write_text(
                'url = "https://models.example/v1/chat/completions"\nmodel = "model"\nkey_file = "key"\n'
            )
            (root / "key").write_text("secret")
            with patch.dict(os.environ, {"SSLKEYLOGFILE": str(root / "keylog")}):
                with self.assertRaises(ValueError):
                    self._load(root)
            self.assertFalse((root / "keylog").exists())

    def test_shared_key_and_ca_leaf_keeps_key_size_limit_in_both_orders(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "shared").write_bytes(b"x" * (64 * 1024 + 1))
            (root / "other").write_text("secret")
            key = 'url = "https://models.example/v1/chat/completions"\nmodel = "model"\nkey_file = "shared"\n'
            ca = 'url = "https://models.example/v1/chat/completions"\nmodel = "model"\nkey_file = "other"\nca_file = "shared"\n'
            for first, second in ((key, ca), (ca, key)):
                (root / "10-first.toml").write_text(first)
                (root / "20-second.toml").write_text(second)
                with self.assertRaises(ValueError):
                    self._load(root)

    def test_binding_uses_captured_immutable_config_and_schema(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            document = root / '10-first.toml'
            document.write_text('url = "https://models.example/v1/chat/completions"\nmodel = "original"\nkey_file = "key"\n')
            (root / 'key').write_text('original-secret')
            specs = self._load(root)
            document.write_text('invalid =')
            (root / 'key').write_text('changed-secret')
            schema = {'type': 'object', 'properties': {'answer': {'type': 'integer'}}}
            endpoints = bind_openai_chat_endpoints(
                specs, submit_interpretation_description='Submit.',
                submit_interpretation_value_schema=schema,
                submit_interpretation_strict=False,
                report_interpretation_problem_description='Report difficulty.',
            )
            schema['properties']['answer']['type'] = 'string'
            self.assertEqual(endpoints.identities, (('10-first', 'original'),))
            self.assertEqual(endpoints.secrets, ('original-secret',))
            value = endpoints.tools[0]['function']['parameters']['properties']['value']
            self.assertEqual(value['properties']['answer']['type'], 'integer')
            with self.assertRaises(FrozenInstanceError):
                specs[0].endpoint.model = 'changed'

    def test_invalid_tool_schema_and_description_are_rejected(self):
        for schema, submit, report, error in (
            ([], 'Submit.', 'Report.', TypeError),
            ({'minimum': float('nan')}, 'Submit.', 'Report.', ValueError),
            ({}, '', 'Report.', ValueError),
            ({}, 'Submit.', ' ', ValueError),
        ):
            with self.subTest(schema=schema, submit=submit, report=report), self.assertRaises(error):
                bind_openai_chat_endpoints(
                    (), submit_interpretation_description=submit,
                    submit_interpretation_value_schema=schema,
                    submit_interpretation_strict=False,
                    report_interpretation_problem_description=report,
                )

    def test_unusable_url_or_empty_key_fails_before_interpretation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            document = root / '10-first.toml'
            key = root / 'key'
            key.write_text('secret')
            for url in ('http://models.example/v1', 'https://user:pass@models.example/v1',
                        'https://models.example/v1?token=secret'):
                document.write_text(f'url = "{url}"\nmodel = "model"\nkey_file = "key"\n')
                with self.subTest(url=url), self.assertRaises(ValueError):
                    self._load(root)
            document.write_text('url = "https://models.example/v1"\nmodel = "model"\nkey_file = "key"\n')
            key.write_text('')
            with self.assertRaises(ValueError):
                self._load(root)
