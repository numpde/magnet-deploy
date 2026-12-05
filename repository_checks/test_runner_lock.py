"""Bind every declared CPU/CUDA native environment to its model and SDK."""

import json
from pathlib import Path
import tomllib
import unittest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


class ModelEnvironmentTests(unittest.TestCase):
    def test_declared_runner_environments_keep_scientific_and_native_dependencies_together(self) -> None:
        declarations = json.loads((REPOSITORY_ROOT / 'compose/images.yaml').read_text())['services']

        for (profile_name, target_declaration) in declarations.items():
            if not profile_name.startswith('runner-'):
                continue

            with self.subTest(profile_name=profile_name):
                environment_selection = target_declaration['x-package']
                project_path = (REPOSITORY_ROOT / 'compose' / environment_selection['project']).resolve()
                project_intent = tomllib.loads(project_path.read_text())

                self.assertTrue(
                    any(
                        requirement.startswith('provider-core==')
                        for requirement in project_intent['project']['dependencies']
                    )
                )

                self.assertEqual(
                    ['cpu-x86_64'] if profile_name.endswith('-cpu') else ['cuda13-x86_64'],
                    environment_selection['groups'],
                )

                self.assertEqual(
                    'https://download.pytorch.org/whl/torch/',
                    project_intent['tool']['wheelhouse']['sources']['torch']['page'],
                )

                self.assertEqual(
                    '8513a7a1d31fe8a4b4a8d6285af8f7f9ecc863f47a8e4fe0fd28ca5c6d770835',
                    project_intent['tool']['wheelhouse']['sources']['antlr4-python3-runtime']['sha256'],
                )

                self.assertEqual('../dependencies/provider-core-native.lock', environment_selection['constraints'])
