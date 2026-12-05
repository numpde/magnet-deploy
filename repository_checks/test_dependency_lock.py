"""Keep the provider environment rooted in the issued API SDK constraints."""

import json
from pathlib import Path
import tomllib
import unittest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


class ProviderEnvironmentTests(unittest.TestCase):
    def test_every_provider_product_uses_the_complete_provider_environment(self) -> None:
        declarations = json.loads((REPOSITORY_ROOT / 'compose/images.yaml').read_text())['services']
        project_intent = tomllib.loads((REPOSITORY_ROOT / 'pyproject.toml').read_text())

        self.assertTrue(
            any(
                requirement.startswith('provider-core[api]==')
                for requirement in project_intent['project']['dependencies']
            )
        )

        for (profile_name, target_declaration) in declarations.items():
            if profile_name.startswith('provider-'):
                with self.subTest(profile_name=profile_name):
                    self.assertEqual('../wheelhouse.lock', target_declaration['x-package']['lock'])

                    self.assertEqual(
                        '../dependencies/provider-core-api.lock',
                        target_declaration['x-package']['constraints']
                    )
