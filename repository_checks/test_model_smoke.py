"""Keep scientific checks isolated from provider credentials and live sessions."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from hub.work import read_record, write_record
from make.model import isolate, plan


class ScientificIsolationTests(unittest.TestCase):
    def test_another_declared_runner_uses_its_check_without_a_role_roster(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / 'checkout'
            run = Path(temporary) / 'operation'
            model = source / 'models/new-science'

            (model / 'runner').mkdir(parents=True)
            (model / 'runner/serve-check.compose.yml').touch()
            inputs = run / 'inputs'

            (inputs / 'image-selection').mkdir(parents=True)

            selected = {
                'provider': {'profile': 'provider-next', 'image': 'sha256:provider'},
                'runner-next': {'profile': 'next-cpu', 'image': 'sha256:runner'},
            }

            write_record(inputs / 'image-selection/deployment.json', {'services': selected})

            write_record(
                inputs / 'build-profiles.json',
                {
                    'x-build-targets': {
                        'next-cpu': {'build': {'dockerfile': 'models/new-science/runner/Dockerfile.runner'}},
                    }
                },
            )

            runner = {
                'image': 'next:local',
                'platform': 'linux/amd64',
                'network_mode': 'none',
                'volumes': [{'type': 'volume', 'source': 'session', 'target': '/run/magnet'}],
            }

            provider = {
                'depends_on': {'runner-next': {}},
                'volumes': [
                    {
                        'type': 'bind',
                        'source': '/private/credential',
                        'target': '/credential',
                    }
                ],
            }

            write_record(inputs / 'rendered.json', {'services': {'provider': provider, 'runner-next': runner}})
            plan(source=source, run=run)
            self.assertEqual(b'runner-next\0', (inputs / 'model-roles.argv').read_bytes())
            phase = inputs / 'model/runner-next'

            client = {
                'image': 'provider:local',
                'entrypoint': ['python', '/existing-scientific-check.py'],
                'volumes': [{'type': 'volume', 'source': 'session', 'target': '/provider/session'}],
            }

            write_record(
                phase / 'rendered.json',
                {
                    'services': {'provider': provider, 'runner-next': runner, 'provider-check': client},
                    'volumes': {'session': {'name': 'incumbent-session', 'driver_opts': {'o': 'uid=65532'}}},
                },
            )

            isolate(source=source, run=run, role='runner-next')
            isolated = read_record(phase / 'compose.json')

            self.assertEqual({'runner-next', 'provider-check'}, set(isolated['services']))
            self.assertEqual('sha256:runner', isolated['services']['runner-next']['image'])
            self.assertEqual('sha256:provider', isolated['services']['provider-check']['image'])
            self.assertEqual(client['entrypoint'], isolated['services']['provider-check']['entrypoint'])
            self.assertEqual({'driver_opts': {'o': 'uid=65532'}}, isolated['volumes']['session'])
            check_source = isolated['services']['provider-check']['volumes'][-1]

            self.assertEqual(str(model), check_source['source'])
            self.assertTrue(check_source['read_only'])
            self.assertFalse(check_source['bind']['create_host_path'])

            # An asset/deployment volume must never become disposable test state.
            rendered = read_record(phase / 'rendered.json')

            rendered['volumes']['session']['external'] = True

            write_record(phase / 'rendered.json', rendered)

            with self.assertRaisesRegex(ValueError, 'session volume session is external'):
                isolate(source=source, run=run, role='runner-next')
