"""Match installed product contracts to the actual selected native images."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from make.deployment import admit_contracts


class ProductNativeContractsTests(unittest.TestCase):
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
