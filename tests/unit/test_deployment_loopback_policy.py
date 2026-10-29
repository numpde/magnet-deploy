"""The selected shared binding owns API route address admission."""

import json
import io
from unittest.mock import patch
import tomllib
import unittest

import magnet_provider.deployment_inputs as deployment_inputs
from magnet_provider_products.default import PRODUCT
import test_deployment_inputs as fixtures


class DeploymentLoopbackPolicyTests(unittest.TestCase):
    def setUp(self):
        fixtures.DeploymentInputsTests.setUp(self)
        selected = self.document['bindings'][0]
        selected['api']['origin'] = 'https://127.0.0.1:8443'
        selected['route'] = {
            'mode': 'mapped', 'interface': 'lo', 'log_level': 'INFO',
            'addresses': ['127.0.0.1=127.0.0.1'],
        }
        self.definition.write_bytes(fixtures._encode(self.document))

    def test_freezer_preserves_mapped_literal_origin(self):
        fixtures.DeploymentInputsTests.freeze(self)
        policy = tomllib.loads((self.output / 'config/provider.toml').read_text())
        self.assertEqual(policy['server_a']['origin'], 'https://127.0.0.1:8443')
        overlay = json.loads((self.output / 'config/delivery.compose.json').read_bytes())
        self.assertEqual(overlay['services']['api']['network_mode'], 'host')
        self.assertEqual((self.output / 'secrets/provider.signing.private.json').read_bytes(), self.credential)

    def test_cli_selects_mapped_literal_binding(self):
        output = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        with patch('sys.stdout', output):
            status = deployment_inputs.main(PRODUCT, ['paths', str(self.definition), 'selected'])
            output.flush()
            paths = output.buffer.getvalue().split(b'\0')
        self.assertEqual(status, 0)
        selected = self.document['bindings'][0]['api']
        self.assertIn(selected['credential_file'].encode(), paths)
        self.assertIn(selected['ca_file'].encode(), paths)
