"""Keep Magnet image-contract admission and exact config grants at its adapter."""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from make import deployment


class DeploymentAdapterTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

        self.rendered = {
            'services': {
                'provider': {
                    'image': 'magnet-deploy/provider-default:local',
                    'platform': 'linux/amd64',
                    'depends_on': {'runner': {}},
                    'command': ['serve-api', '/config/provider.toml'],
                    'volumes': [
                        {
                            'type': 'bind',
                            'source': '/captured/config',
                            'target': '/config',
                            'read_only': True,
                            'bind': {'create_host_path': False},
                        },
                        {'type': 'volume', 'source': 'runtime', 'target': '/state'},
                    ],
                },
                'runner': {'image': 'magnet-deploy/runner-e01-cpu:local', 'platform': 'linux/amd64'},
            }
        }

        self.images = [
            {
                'id': 'sha256:' + '1' * 64,
                'user': '1000:1000',
                'labels': {
                    'io.magnet.image.input-id': 'sha256:' + 'a' * 64,
                    'io.magnet.image.role': 'provider',
                    'io.magnet.provider.contract-inventory.v2': json.dumps(
                        {
                            'implementations': [
                                {'runner_ref': 'e_01_jvae_nmrexp', 'runner_contract_id': 'selected-contract'},
                            ]
                        }
                    ),
                },
            },
            {
                'id': 'sha256:' + '2' * 64,
                'labels': {
                    'io.magnet.image.input-id': 'sha256:' + 'b' * 64,
                    'io.magnet.image.role': 'runner',
                    'io.magnet.runner.ref': 'e_01_jvae_nmrexp',
                    'io.magnet.runner.contract-id': 'selected-contract',
                    'io.magnet.runner.target': 'cpu-x86_64',
                },
            },
        ]

        for (index, digit) in enumerate(('a', 'b')):
            (self.directory / f'image-{index}.input-id').write_text('sha256:' + digit * 64 + '\n')

    def test_current_inputs_admit_the_parent_declared_native_contract(self):
        deployment.admit_images(self.rendered, self.images, self.directory)

    def test_changed_input_or_native_contract_refuses_admission(self):
        for (index, label, value) in (
            (0, 'io.magnet.image.input-id', 'sha256:' + '9' * 64),
            (1, 'io.magnet.runner.contract-id', 'other-contract'),
            (1, 'io.magnet.runner.target', 'cuda'),
        ):
            with self.subTest(label=label):
                images = copy.deepcopy(self.images)
                images[index]['labels'][label] = value

                with self.assertRaises(ValueError):
                    deployment.admit_images(self.rendered, images, self.directory)

    def test_queries_use_the_existing_profile_and_input_id_owner(self):
        deployment.capture_image_queries(Path('/reviewed-root'), self.rendered, 'b' * 40, self.directory)
        command = (self.directory / 'image-1.argv').read_bytes().split(b'\0')[:-1]

        self.assertEqual(
            [
                b'bash',
                b'/reviewed-root/scripts/image-build-inputs.sh',
                b'id',
                b'runner',
                b'b' * 40,
                b'linux/amd64',
                b'e_01_jvae_nmrexp',
                b'cpu-x86_64',
            ],
            command,
        )

    def test_configuration_probe_uses_the_real_shared_grant_projection(self):
        prefix = self.directory / 'config'

        deployment.config_probe(self.rendered, self.images, prefix)
        self.assertEqual(b'validate-startup\0/config/provider.toml\0', prefix.with_suffix('.application').read_bytes())
        grants = prefix.with_suffix('.grants').read_bytes()

        self.assertIn(b'type=bind,src=/captured/config,dst=/config,readonly', grants)
        self.assertNotIn(b'/state', grants)
        self.assertEqual(b'', prefix.with_suffix('.volumes').read_bytes())
