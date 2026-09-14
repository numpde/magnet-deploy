"""Exercise offline deployment inspection admission with a controlled Docker boundary."""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path('/reviewed-root')


class JournalInspectionTests(unittest.TestCase):
    def load(self):
        spec = importlib.util.spec_from_file_location('journal_reader', ROOT / 'scripts/provider-journal-inspect.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_owned_stopped_inventory_has_only_readonly_volume_authority(self):
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        output = {'schema_id': 'magnet.journal_inspection.v1', 'recorded_owner': 'origin|provider', 'current_automation': 'stopped', 'inventory_scope': 'retained_terminal_obligations', 'next_actor': 'provider_operator', 'next_action': 'Inspect before restart.', 'observed_at': '2026-09-14T00:00:00+00:00', 'records': []}
        calls = []
        def docker(arguments):
            calls.append(arguments)
            if arguments[:2] == ['volume', 'inspect']:
                return json.dumps([volume]).encode()
            if arguments[0] == 'ps':
                return b''
            return json.dumps(output).encode()
        with patch.object(module, 'docker', side_effect=docker):
            self.assertEqual(json.loads(module.inspect(ROOT, 'project', 'fixture', 'sha256:' + 'a' * 64)), output)
        run = calls[-1]
        self.assertIn('--network=none', run)
        self.assertIn('--read-only', run)
        self.assertIn('--user=65532:65532', run)
        self.assertEqual(run.count('--mount'), 1)
        self.assertIn('type=volume,src=project_terminal-outbox,dst=/var/lib/magnet-provider/terminal,readonly', run)

    def test_foreign_running_and_malformed_inventory_reject_before_run(self):
        module = self.load()
        for case in ('foreign_volume', 'foreign_attachment', 'running', 'inconsistent', 'malformed'):
            with self.subTest(case=case):
                calls = []
                volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'wrong' if case == 'foreign_volume' else 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
                container = {'Id': 'a' * 64, 'State': {'Running': case in ('running', 'inconsistent'), 'Status': 'running' if case == 'running' else 'exited'}, 'Config': {'Labels': {'com.docker.compose.project': 'wrong' if case == 'foreign_attachment' else 'project', 'com.docker.compose.project.working_dir': str(ROOT), 'io.magnet.deployment': 'fixture', 'com.docker.compose.oneoff': 'False'}}}
                def docker(arguments):
                    calls.append(arguments)
                    if arguments[:2] == ['volume', 'inspect']:
                        return json.dumps([volume]).encode()
                    if arguments[0] == 'ps':
                        return ('a' * 64).encode()
                    return json.dumps([None if case == 'malformed' else container]).encode()
                with patch.object(module, 'docker', side_effect=docker), self.assertRaises(ValueError):
                    module.inspect(ROOT, 'project', 'fixture', 'sha256:' + 'a' * 64)
                self.assertFalse(any(call[0] == 'run' for call in calls))

    def test_malformed_image_output_is_not_forwarded(self):
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        for output in (b'{"records":[null]}', b'not json', b'{"body_base64":"private"}'):
            with self.subTest(output=output), patch.object(module, 'docker', side_effect=[json.dumps([volume]).encode(), b'', b'', output]):
                with self.assertRaises(ValueError):
                    module.inspect(ROOT, 'project', 'fixture', 'sha256:' + 'a' * 64)


    def test_timeout_removes_only_owned_inspection_container(self):
        import subprocess
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        calls = []
        def docker(arguments):
            calls.append(arguments)
            if arguments[:2] == ['volume', 'inspect']:
                return json.dumps([volume]).encode()
            if arguments[0] == 'ps':
                return b'a' * 64 if any(value.startswith('name=') for value in arguments) else b''
            if arguments[0] == 'run':
                raise subprocess.TimeoutExpired('docker', 60)
            if arguments[0] == 'inspect':
                run = next(call for call in calls if call[0] == 'run')
                label = run[run.index('--label') + 1].split('=', 1)
                return json.dumps([{'Id': 'a' * 64, 'Name': '/' + run[run.index('--name') + 1], 'Config': {'Labels': {label[0]: label[1]}}}]).encode()
            return b''
        with patch.object(module, 'docker', side_effect=docker), self.assertRaises(subprocess.TimeoutExpired):
            module.inspect(ROOT, 'project', 'fixture', 'sha256:' + 'a' * 64)
        run = next(call for call in calls if call[0] == 'run')
        self.assertIn('--name', run)
        self.assertEqual(calls[-1], ['rm', '-f', 'a' * 64])

    def test_cleanup_uncertainty_retains_original_failure_and_operator_handoff(self):
        import subprocess
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        for failure in ('ps', 'inspect', 'rm', 'malformed_ps', 'wrong_id', 'wrong_name', 'wrong_label'):
            with self.subTest(failure=failure):
                calls = []
                original = subprocess.TimeoutExpired('docker', 60)
                def docker(arguments):
                    calls.append(arguments)
                    if arguments[:2] == ['volume', 'inspect']:
                        return json.dumps([volume]).encode()
                    if arguments[0] == 'run':
                        raise original
                    if arguments[0] == 'ps' and not any(value.startswith('name=') for value in arguments):
                        return b''
                    if arguments[0] == failure:
                        raise ValueError('Docker cleanup unavailable')
                    if arguments[0] == 'ps':
                        return b'bad-id' if failure == 'malformed_ps' else b'a' * 64
                    if arguments[0] == 'inspect':
                        run = next(call for call in calls if call[0] == 'run')
                        label = run[run.index('--label') + 1].split('=', 1)
                        return json.dumps([{'Id': ('b' if failure == 'wrong_id' else 'a') * 64, 'Name': '/wrong' if failure == 'wrong_name' else '/' + run[run.index('--name') + 1], 'Config': {'Labels': {label[0]: 'wrong' if failure == 'wrong_label' else label[1]}}}]).encode()
                    return b''
                with patch.object(module, 'docker', side_effect=docker), self.assertRaises(ValueError) as caught:
                    module.inspect(ROOT, 'project', 'fixture', 'sha256:' + 'a' * 64)
                run = next(call for call in calls if call[0] == 'run')
                self.assertIs(caught.exception.__cause__, original)
                for expected in ('timed out', 'cleanup unconfirmed', run[run.index('--name') + 1], run[run.index('--label') + 1], 'operator', 'verify', 'volume'):
                    self.assertIn(expected, str(caught.exception))
                if failure != 'rm':
                    self.assertFalse(any(call[0] == 'rm' for call in calls))
