"""The disposable proof route uses observed fixture ownership and SDK grants."""

import importlib.util
import json
from pathlib import Path
import tempfile
import tomllib
import unittest

import tomli_w
from provider_core.deployment_binding import BindingDefinitionRejected
from provider_core.deployment_route import RouteProjectionRejected


_spec = importlib.util.spec_from_file_location('provider_route_fixture', '/test-suites/integration/provider_route_fixture.py')
_fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fixture)


class ProviderRouteFixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.policy, self.frozen, self.compose = (self.root / name for name in ('input.toml', 'output.toml', 'route.json'))
        self.original = {
            'schema_id': 'magnet.provider.process.config.v1-7', 'product_id': 'proof',
            'signing_identity': {'profile': 'run', 'provider_ref': 'provider:fixture', 'credential_ref': 'credential:fixture'},
            'server_a': {'origin': 'https://fixture:8443', 'topology': 'dev-local',
                         'http_io_timeout_seconds': 30, 'retirement_seconds': 3,
                         'tls_ca_certificate_path': '/run/config/magnet-provider/server-a-ca.crt'},
            'delivery': {'socket_path': '/run/provider-delivery/api.sock', 'socket_group_id': 65531,
                         'exchange_seconds': 30, 'retirement_seconds': 5},
            'implementations': {'e01': {'operational_poll_interval_seconds': 1}},
        }
        self.policy.write_text(tomli_w.dumps(self.original))
        self.inputs = {'network_id': 'a' * 64, 'fixture_ip': '192.0.2.7',
                       'image': 'sha256:' + 'b' * 64, 'project': 'magnet-proof-fixture'}

    def prepare(self, **changes):
        return _fixture.prepare_route(self.policy, self.frozen, self.compose, **(self.inputs | changes))

    def test_projects_real_sdk_route_and_preserves_fixture_policy(self):
        self.prepare()
        policy = tomllib.loads(self.frozen.read_text())
        overlay = json.loads(self.compose.read_text())
        self.assertEqual(policy['schema_id'], 'magnet.provider.process.config.v1-7')
        self.assertEqual(policy['server_a']['origin'], self.original['server_a']['origin'])
        self.assertEqual(policy['server_a']['tls_ca_certificate_path'], self.original['server_a']['tls_ca_certificate_path'])
        self.assertEqual(policy['signing_identity'], self.original['signing_identity'])
        self.assertEqual(policy['delivery'], self.original['delivery'])
        self.assertEqual(policy['implementations'], self.original['implementations'])
        provider = overlay['services']['provider']
        self.assertEqual(set(overlay['services']), {'provider', 'delivery', 'api', 'api-init'})
        self.assertEqual(len(provider['volumes']), 1)
        mount = provider['volumes'][0]
        self.assertTrue(mount['read_only'])
        self.assertEqual(policy['server_a']['proxy_socket'], mount['target'] + '/proxy.sock')
        proxy_role, = provider['depends_on']
        self.assertEqual(proxy_role, 'api')
        self.assertEqual(provider['depends_on'][proxy_role], {'condition': 'service_healthy'})
        self.assertEqual(overlay['services']['delivery']['volumes'], [mount])
        self.assertEqual(overlay['services']['delivery']['depends_on'], provider['depends_on'])
        proxy = overlay['services'][proxy_role]
        self.assertEqual(proxy['labels']['io.magnet.deployment'], self.inputs['project'])
        self.assertEqual(proxy['image'], self.inputs['image'])
        self.assertEqual(proxy['user'], '65532:65532')
        self.assertIn('provider_core.provider_proxy', proxy['entrypoint'])
        self.assertIn('fixture:8443', proxy['command'])
        self.assertIn('fixture=192.0.2.7', proxy['command'])
        self.assertEqual(overlay['networks'][proxy_role], {'external': True, 'name': self.inputs['network_id']})
        self.assertNotIn('default', overlay['networks'])
        self.assertEqual(proxy['volumes'][0]['source'], mount['source'])
        initializer, = proxy['depends_on']
        self.assertEqual(initializer, 'api-init')
        self.assertEqual(proxy['depends_on'][initializer], {'condition': 'service_completed_successfully'})
        self.assertEqual(overlay['services'][initializer]['labels']['org.nmr-provider-tools.route-role'], 'initializer')
        self.assertEqual(overlay['services'][initializer]['labels']['io.magnet.deployment'], self.inputs['project'])
        self.assertEqual(overlay['volumes'][mount['source']]['labels']['io.magnet.deployment'], self.inputs['project'])
        self.assertEqual(overlay['services'][initializer]['volumes'][0]['source'], mount['source'])
        self.assertNotIn('credential', json.dumps(proxy))
        self.assertEqual(self.frozen.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.compose.stat().st_mode & 0o777, 0o600)

    def test_rejects_bad_network_address_or_image_before_output(self):
        for changes in ({'network_id': 'short'}, {'fixture_ip': 'invalid'}, {'image': 'latest'}):
            with self.subTest(changes=changes):
                with self.assertRaises((BindingDefinitionRejected, RouteProjectionRejected)):
                    self.prepare(**changes)
                self.assertFalse(self.frozen.exists())
                self.assertFalse(self.compose.exists())
