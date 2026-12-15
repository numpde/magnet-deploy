"""Match installed product contracts to the actual selected native images."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from make import deployment
from make.deployment import admit_contracts


class ProductNativeContractsTests(unittest.TestCase):
    def test_product_and_native_probes_use_explicit_roles_from_verified_facts(self) -> None:
        with TemporaryDirectory() as temporary:
            inputs = Path(temporary)

            rendered = {
                'services': {
                    'provider': {
                        'image': 'provider:local',
                        'command': ['--config', '/config/provider.toml'],
                        'depends_on': {'runner-e01': {}},
                    },
                    'runner-e01': {'image': 'runner:local'},
                }
            }

            facts = {
                'runner:local': {'id': 'sha256:' + 'b' * 64, 'user': '65532:65532'},
                'provider:local': {'id': 'sha256:' + 'a' * 64, 'user': '65532:65532'},
            }

            image_facts_path = inputs / 'image-facts.json'

            image_facts_path.write_text(json.dumps(facts))

            with patch.object(deployment, 'service_probe', autospec=True) as probe:
                deployment.prepare_probes(rendered, image_facts_path, inputs)

            self.assertEqual(['provider', 'provider', 'runner-e01'], [call.args[1] for call in probe.call_args_list])

            for call in probe.call_args_list:
                self.assertEqual(facts[rendered['services'][call.args[1]]['image']], call.args[2])

            self.assertEqual(b'runner-e01\0', (inputs / 'runners.argv').read_bytes())

    def test_selected_native_contracts_match_the_installed_product(self) -> None:
        with TemporaryDirectory() as contract_fixture_directory:
            operation_logs = Path(contract_fixture_directory) / 'logs'

            operation_logs.mkdir()

            rendered_deployment = {
                'services': {
                    'provider': {'depends_on': {'runner-e01': {}}},
                    'runner-e01': {},
                },
            }

            (operation_logs / 'contracts.stdout').write_text(
                json.dumps(
                    {
                        'implementations': [
                            {'runner_ref': 'e_01_jvae_nmrexp', 'runner_contract_id': 'magnet.e01.sdk-science.v1'}
                        ]
                    }
                )
            )

            native_identity = {'runner_ref': 'e_01_jvae_nmrexp', 'runner_contract_id': 'magnet.e01.sdk-science.v1'}

            (operation_logs / 'runner-e01.stdout').write_text(json.dumps(native_identity))
            admit_contracts(rendered_deployment=rendered_deployment, operation_logs=operation_logs)
            native_identity['runner_contract_id'] = 'magnet.other.v1'

            (operation_logs / 'runner-e01.stdout').write_text(json.dumps(native_identity))

            with self.assertRaisesRegex(ValueError, 'native images do not cover'):
                admit_contracts(rendered_deployment=rendered_deployment, operation_logs=operation_logs)
