"""Exercise offline deployment inspection admission with a controlled Docker boundary."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path('/reviewed-root')


class JournalReaderSelectionTests(unittest.TestCase):
    """Exercise Bash selection with real metadata, not Git/image/volume access."""

    def run_selection(self, root, **inputs):
        source = (ROOT / 'scripts/provider-deployment.sh').read_text()
        body = source.split('\ninspect_deployment_journal() {', 1)[1].split('\nrun_deployment_down() {', 1)[0]
        setup = r'''
set -euo pipefail
repo_root=$1
source "$2/scripts/operator-input.sh"
source "$2/scripts/provider-product-admission.sh"
action=journal-inspect
deployment_project_prefix=fixture
IMAGE_PLATFORM=linux/amd64
image_build_inputs=fixture_image_inputs
local_image_reference="$2/scripts/local-image-reference.sh"
image_identity_resolver=fixture_image_identity
fail() { printf '%s\n' "$@" >&2; exit 2; }
resolve_observed_deployment() { printf -v "$1" '%s' saved; }
acquire_runtime_lock() { :; }
require_source_executable() { :; }
require_source_file() { :; }
read_preview_revision() { printf -v "$1" '%040d' 1; }
if [[ -n "${SELECT_TARGET_STATUS:-}" ]]; then
    read_deployment_product() { return "$SELECT_TARGET_STATUS"; }
fi
fixture_image_inputs() {
    printf 'input %s\n' "$*" >> "$repo_root/calls"
    printf 'sha256:%064d\n' 2
}
fixture_image_identity() {
    printf 'image %s\n' "$*" >> "$repo_root/calls"
    [[ "${FAIL_IMAGE:-0}" != 1 ]] || return 2
    printf 'sha256:%064d\n' 3
}
python3() {
    if [[ "${3:-}" == "$repo_root/scripts/provider-journal-inspect.py" ]]; then
        printf 'reader %s\n' "$*" >> "$repo_root/calls"
    else
        command python3 "$@"
    fi
}
'''
        return subprocess.run(
            ['bash', '-c', setup + '\ninspect_deployment_journal() {' + body + '\ninspect_deployment_journal',
             'bash', str(root), str(ROOT)],
            env={'PATH': os.environ['PATH']} | inputs,
            capture_output=True, text=True, check=False,
        )

    def test_saved_and_explicit_reader_choices_never_default_or_change_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'scripts').mkdir()
            (root / 'scripts/toml-to-bash.py').write_bytes((ROOT / 'scripts/toml-to-bash.py').read_bytes())
            for product in ('default', 'g01_local'):
                declaration = root / 'products' / product / 'provider-deployment.toml'
                declaration.parent.mkdir(parents=True)
                declaration.write_text(f'product_id = "{product}"\n')
            targets = root / 'config/deployments/saved/deployment.toml'
            targets.parent.mkdir(parents=True)
            cases = (
                ('g01_local', {}, 0, 'g01_local'),
                ('default', {}, 0, 'default'),
                ('g01_local', {'READER_PRODUCT_INPUT': 'default', 'READER_PRODUCT_INPUT_ORIGIN': 'command line'}, 0, 'default'),
                ('damaged', {}, 2, None),
                (None, {'READER_PRODUCT_INPUT': 'g01_local', 'READER_PRODUCT_INPUT_ORIGIN': 'command line'}, 0, 'g01_local'),
                ('damaged', {'READER_PRODUCT_INPUT': 'g01_local', 'READER_PRODUCT_INPUT_ORIGIN': 'command line'}, 0, 'g01_local'),
                (None, {'READER_PRODUCT_INPUT': 'missing', 'READER_PRODUCT_INPUT_ORIGIN': 'command line'}, 2, None),
                (None, {'READER_PRODUCT_INPUT': '', 'READER_PRODUCT_INPUT_ORIGIN': 'command line'}, 2, None),
                (None, {'SELECT_TARGET_STATUS': '130'}, 130, None),
                (None, {'SELECT_TARGET_STATUS': '143'}, 143, None),
                ('g01_local', {'FAIL_IMAGE': '1'}, 2, 'g01_local'),
            )
            for product, inputs, expected_status, selected in cases:
                with self.subTest(product=product, inputs=inputs):
                    (root / 'calls').unlink(missing_ok=True)
                    if product is None:
                        targets.unlink(missing_ok=True)
                    elif product == 'damaged':
                        targets.write_text('not TOML')
                    else:
                        targets.write_text(f'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "{product}"\n')
                    retained = targets.read_bytes() if targets.exists() else None
                    result = self.run_selection(root, **inputs)
                    self.assertEqual(result.returncode, expected_status, result.stderr)
                    self.assertEqual(targets.read_bytes() if targets.exists() else None, retained)
                    calls = (root / 'calls').read_text().splitlines() if (root / 'calls').exists() else []
                    if selected is None:
                        self.assertEqual(calls, [])
                    else:
                        self.assertEqual(len(calls), 3 if expected_status == 0 else 2)
                        self.assertTrue(calls[0].endswith(' linux/amd64 ' + selected), calls)
                    if product == 'damaged' and not inputs:
                        self.assertIn('READER_PRODUCT=<product>', result.stderr)

    def test_reader_input_rejects_ambient_and_effectful_actions_before_dispatch(self):
        for action, origin in (('journal-inspect', 'environment'), ('journal-archive-closed', 'command line'), ('up', 'command line')):
            with self.subTest(action=action, origin=origin):
                result = subprocess.run(
                    ['bash', str(ROOT / 'scripts/provider-deployment.sh'), action],
                    env={'PATH': os.environ['PATH'], 'READER_PRODUCT_INPUT': 'g01_local', 'READER_PRODUCT_INPUT_ORIGIN': origin},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, '')
                self.assertIn('reader' if origin == 'environment' else 'READER_PRODUCT', result.stderr)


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

class JournalArchiveWrapperTests(unittest.TestCase):
    load = JournalInspectionTests.load
    def test_archive_mounts_only_selected_api_authority_and_writable_journal(self):
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        output = {'schema_id': 'magnet.journal_archive.v1', 'archive_key': 'key',
            'record_digest': 'sha256:' + 'a' * 64, 'execution_attempt_ref': 'attempt',
            'observed_state': 'expired', 'archive_database': '/var/lib/magnet-provider/terminal/terminal.sqlite3',
            'command_retained': True, 'delivery': 'unconfirmed', 'api_mutation': 'none',
            'current_automation': 'stopped', 'next_actor': 'provider_operator', 'next_action': 'Inspect then restart.'}
        calls = []
        def docker(arguments):
            calls.append(arguments)
            if arguments[:2] == ['volume', 'inspect']:
                return json.dumps([volume]).encode()
            if arguments[0] == 'ps':
                return b''
            return json.dumps(output).encode()
        selection = ['key', 'attempt', 'sha256:' + 'a' * 64, 'Investigated $literal; evidence.']
        with patch.object(module, 'docker', side_effect=docker):
            module.inspect(ROOT, 'project', 'fixture', 'sha256:' + 'b' * 64,
                archive=selection, authority=('/provider.toml', '/credential.json', '/ca.crt'), maximum_shutdown_drain_seconds='241')
        run = calls[-1]
        self.assertNotIn('--network=none', run)
        self.assertIn('--read-only', run)
        self.assertIn('type=volume,src=project_terminal-outbox,dst=/var/lib/magnet-provider/terminal', run)
        self.assertEqual(run.count('--mount'), 4)
        self.assertIn('--entrypoint=magnet-provider-product', run)
        self.assertIn('--maximum-shutdown-drain-seconds=241', run)
        self.assertEqual(run[-1], '--reason=' + selection[-1])
        self.assertNotIn('interpreter', ' '.join(run))

    def test_archive_observer_failure_reports_uncertainty_after_exact_cleanup(self):
        import contextlib
        import io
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
        errors = io.StringIO()
        argv = ['helper', str(ROOT), 'project', 'fixture', 'image', 'key', 'attempt', 'digest', 'reason', '/config', '/credential', '', '241']
        with patch.object(module, 'docker', side_effect=docker), patch.object(module.sys, 'argv', argv), contextlib.redirect_stderr(errors):
            self.assertEqual(module.main(), 2)
        self.assertEqual(calls[-1], ['rm', '-f', 'a' * 64])
        self.assertIn('archive state may be uncertain', errors.getvalue())
        self.assertIn('same selection', errors.getvalue())

    def test_archive_failure_forwards_only_closed_owned_diagnostic(self):
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        failure = {'schema_id': 'magnet.journal_archive_failure.v1', 'error': 'Selected record digest changed.',
            'archive_state': 'unconfirmed', 'next_actor': 'provider_operator',
            'next_action': 'Preserve and inspect before retrying the same selection or restarting.'}
        for raw, expected in ((json.dumps(failure).encode(), 'Selected record digest changed.'),
                (b'private raw payload', 'Invalid'), (json.dumps({**failure, 'body': 'private'}).encode(), 'Invalid')):
            def docker(arguments):
                if arguments[:2] == ['volume', 'inspect']:
                    return json.dumps([volume]).encode()
                if arguments[0] == 'ps':
                    return b''
                raise module.DockerJournalFailure(raw)
            with self.subTest(raw=raw), patch.object(module, 'docker', side_effect=docker), self.assertRaisesRegex(ValueError, expected) as caught:
                module.inspect(ROOT, 'project', 'fixture', 'image', archive=['key', 'attempt', 'digest', 'reason'], authority=('/config', '/credential', ''), maximum_shutdown_drain_seconds='241')
            self.assertNotIn('private', str(caught.exception))

    def test_archive_cause_survives_cleanup_failure_without_forwarding_raw_output(self):
        import contextlib
        import io
        module = self.load()
        volume = {'Name': 'project_terminal-outbox', 'Labels': {'com.docker.compose.project': 'project', 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': 'fixture'}}
        failure = {'schema_id': 'magnet.journal_archive_failure.v1', 'error': 'Selected record digest changed.',
            'archive_state': 'unconfirmed', 'next_actor': 'provider_operator',
            'next_action': 'Preserve and inspect before retrying the same selection or restarting.'}
        for raw, expected in ((json.dumps(failure).encode(), failure['error']),
                (b'private raw payload', 'Invalid'),
                (json.dumps({**failure, 'body': 'private payload'}).encode(), 'Invalid')):
            calls = []
            def docker(arguments):
                calls.append(arguments)
                if arguments[:2] == ['volume', 'inspect']:
                    return json.dumps([volume]).encode()
                if arguments[0] == 'ps':
                    return b'a' * 64 if any(value.startswith('name=') for value in arguments) else b''
                if arguments[0] == 'run':
                    raise module.DockerJournalFailure(raw)
                if arguments[0] == 'inspect':
                    run = next(call for call in calls if call[0] == 'run')
                    label = run[run.index('--label') + 1].split('=', 1)
                    return json.dumps([{'Id': 'a' * 64, 'Name': '/' + run[run.index('--name') + 1], 'Config': {'Labels': {label[0]: label[1]}}}]).encode()
                raise ValueError('Docker removal could not be confirmed')
            errors = io.StringIO()
            argv = ['helper', str(ROOT), 'project', 'fixture', 'image', 'key', 'attempt', 'digest', 'reason', '/config', '/credential', '', '241']
            with self.subTest(raw=raw), patch.object(module, 'docker', side_effect=docker), patch.object(module.sys, 'argv', argv), contextlib.redirect_stderr(errors):
                self.assertEqual(module.main(), 2)
            text = errors.getvalue()
            self.assertEqual(calls[-1], ['rm', '-f', 'a' * 64])
            self.assertIn(expected, text)
            self.assertIn('cleanup unconfirmed', text)
            self.assertIn('Docker removal could not be confirmed', text)
            self.assertIn('verify its exact name and label', text)
            self.assertIn('archive state may be uncertain', text)
            self.assertNotIn('private', text)
            print('ARCHIVE_CLEANUP_FAILURE_OUTPUT=' + text.strip())
