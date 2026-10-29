"""Freeze selected API route grants for production and candidate validation."""

import json
from pathlib import Path
import tempfile
import tomllib
import unittest

from provider_core.deployment_binding import parse_deployment_bindings
from provider_core.deployment_route import NamedRouteVolume, render_api_route
from magnet_provider.deployment_inputs import freeze_provider_inputs
from magnet_provider_products.default import PRODUCT
from test_deployment_inputs import _credential, _definition, _encode, _grant


class DeploymentApiRouteTests(unittest.TestCase):
    def test_selected_route_uses_distinct_validation_grant_and_frozen_resolver(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            grants, output = root / 'grants', root / 'output'
            (output / 'config').mkdir(parents=True)
            (output / 'secrets').mkdir()
            document = _definition()
            selected = document['bindings'][0]
            selected['route'] = {'mode': 'external', 'interface': 'lo', 'log_level': 'INFO',
                                 'resolver_file': '/selected/resolv.conf'}
            document['bindings'][1]['route'] = {
                'mode': 'external', 'interface': 'lo', 'log_level': 'INFO',
                'resolver_file': '/unselected/missing-resolv.conf',
            }
            definition, policy = root / 'bindings.toml', root / 'provider.toml'
            definition.write_bytes(_encode(document))
            policy.write_bytes(Path('/reviewed-root/config/provider.toml.example').read_bytes())
            _grant(grants, selected['api']['credential_file'], _credential())
            _grant(grants, selected['api']['ca_file'], b'authored CA\n')
            resolver = b'nameserver 192.0.2.53\n'
            original = _grant(grants, selected['route']['resolver_file'], resolver)
            bundle = Path('/private/bundles/generation-Ab12')
            project = 'magnet-deploy-provider-fixture'
            validation_project = 'explicit-validation-fixture'
            image = 'sha256:' + 'a' * 64
            freeze_provider_inputs(PRODUCT, policy, definition, 'selected', output, bundle,
                                   input_root=grants, provider_image=image, project=project, deployment='fixture',
                                   validation_project=validation_project)

            binding = parse_deployment_bindings(definition.read_bytes()).selected('selected')
            settings = dict(image=image, interpreter='/usr/local/bin/python', uid=65532, gid=65532,
                            storage=NamedRouteVolume(), service_name='api',
                            input_sources={selected['route']['resolver_file']: str(bundle / 'config/api-resolv.conf')})
            production = render_api_route(binding, namespace=project, **settings)
            validation = render_api_route(binding, namespace=validation_project, **settings)
            main = json.loads((output / 'config/delivery.compose.json').read_bytes())
            candidate = json.loads((output / 'config/validation-route.compose.json').read_bytes())
            frozen_policy = tomllib.loads((output / 'config/provider.toml').read_text())
            self.assertEqual(frozen_policy['server_a']['origin'], selected['api']['origin'])
            self.assertEqual(frozen_policy['server_a']['proxy_socket'], production.client_socket)
            self.assertEqual(production.client_socket, validation.client_socket)
            self.assertNotEqual(production.client_mount['source'], validation.client_mount['source'])
            self.assertEqual((output / 'config/api-resolv.conf').read_bytes(), resolver)
            original.write_bytes(b'nameserver 192.0.2.54\n')
            self.assertEqual((output / 'config/api-resolv.conf').read_bytes(), resolver)
            self.assertEqual(main['volumes']['shared-delivery'], {'external': True, 'name': binding.ipc_volume})
            self.assertIn(production.client_mount, main['services']['provider']['volumes'])
            self.assertIn(validation.client_mount, candidate['services']['provider']['volumes'])
            self.assertNotIn(production.client_mount, candidate['services']['provider']['volumes'])
            self.assertEqual(sum(m['target'] == production.client_mount['target'] for m in candidate['services']['provider']['volumes']), 1)
            for actual, projection in ((main, production), (candidate, validation)):
                self.assertEqual(set(projection.compose['services']), {'api', 'api-init'})
                provider = actual['services']['provider']
                self.assertEqual(provider['depends_on'], projection.client_depends_on)
                for role, rendered in projection.compose['services'].items():
                    service = actual['services'][role]
                    self.assertEqual(service['image'], image)
                    self.assertEqual(service['user'], rendered['user'])
                    self.assertEqual(service['labels']['org.nmr-provider-tools.route-role'], rendered['labels']['org.nmr-provider-tools.route-role'])
                    self.assertEqual(service['labels']['io.magnet.deployment'], 'fixture')
                    self.assertEqual(service['volumes'], rendered['volumes'])
                    mounts = json.dumps(service['volumes'])
                    self.assertNotIn('provider.signing.private.json', mounts)
                    self.assertNotIn(selected['api']['credential_file'], mounts)
                self.assertEqual(set(actual['services']) - {'provider'}, set(projection.compose['services']))
                for name, volume in projection.compose['volumes'].items():
                    self.assertEqual(actual['volumes'][name]['name'], volume['name'])
                    self.assertEqual(actual['volumes'][name]['labels']['io.magnet.deployment'], 'fixture')
            self.assertEqual(main['services'][next(iter(production.client_depends_on))]['user'], '65532:65532')
