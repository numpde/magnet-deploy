"""Import an issued SDK bundle without hand-editing coupled release inputs."""

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch


class ProviderCoreUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / 'checkout'
        self.bundle = Path(self.temporary.name) / 'artifacts'
        self.bundle.mkdir()
        (self.root / 'scripts').mkdir(parents=True)
        shutil.copyfile('/reviewed-root/scripts/acquisition-bootstrap.py',
                        self.root / 'scripts/acquisition-bootstrap.py')
        self.helper = runpy.run_path('/reviewed-root/scripts/provider-core-upgrade.py')
        self.upgrade = self.helper['upgrade']
        self.version = '1.2.3'
        self.files = {
            'provider_core-1.2.3-py3-none-any.whl': b'exact released wheel',
            'provider_core-1.2.3-install.lock': b'complete issued API lock\n',
            'provider_core-1.2.3-native-install.lock': b'complete issued native lock\n',
        }
        self.members = {'acquisition_tool/owner.sh': b'owner\n',
                        'linux_idmap/__init__.py': b'identity\n'}
        archive = self.bundle / 'acquisition-owner-1.2.3.tar.gz'
        with tarfile.open(archive, 'w:gz') as stream:
            for name, content in self.members.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                member.mode = 0o644
                stream.addfile(member, io.BytesIO(content))
        self.files[archive.name] = archive.read_bytes()
        for name, content in self.files.items():
            (self.bundle / name).write_bytes(content)
        self.record = {
            'source_revision': 'a' * 40,
            'files': {name: hashlib.sha256(content).hexdigest() for name, content in self.files.items()},
            'acquisition_source_files': {name: {
                'mode': 0o644, 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest(),
            } for name, content in self.members.items()},
            'issuer_extension': {'preserve': 'exact bytes, including indentation'},
        }
        self.record_path = self.bundle / 'provider_core-1.2.3-release.json'
        self.record_bytes = (json.dumps(self.record, indent=3) + '\n').encode()
        self.record_path.write_bytes(self.record_bytes)
        self.record_hash = hashlib.sha256(self.record_bytes).hexdigest()
        (self.root / 'dependencies').mkdir()
        (self.root / 'dependencies/provider-core-release.json').write_text(json.dumps({
            'acquisition_source_files': {'acquisition_tool/old.py': {
                'mode': 0o644, 'size': 3, 'sha256': hashlib.sha256(b'old').hexdigest(),
            }},
        }))
        (self.root / 'bootstrap/acquisition/acquisition_tool').mkdir(parents=True)
        (self.root / 'bootstrap/acquisition/acquisition_tool/old.py').write_bytes(b'old')
        (self.root / 'provider-core-release.json').write_bytes(b'old pin\n')
        (self.root / 'provider-core-install.lock').write_bytes(b'old API lock\n')
        (self.root / 'provider-core-native-install.lock').write_bytes(b'old native lock\n')
        (self.root / 'unrelated').write_bytes(b'preserve me')

    def tree_bytes(self):
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob('*') if path.is_file()}

    def run_upgrade(self):
        self.upgrade(self.root, self.bundle, self.version, self.record_hash)

    def assert_imported(self):
        self.assertEqual(self.record_bytes, (self.root / 'dependencies/provider-core-release.json').read_bytes())
        for profile, issued in (('install', 'install'), ('native-install', 'native-install')):
            self.assertEqual(self.files[f'provider_core-1.2.3-{issued}.lock'],
                             (self.root / f'provider-core-{profile}.lock').read_bytes())
        pin = json.loads((self.root / 'provider-core-release.json').read_bytes())
        self.assertEqual('1.2.3', pin['version'])
        self.assertEqual('a' * 40, pin['source_revision'])
        self.assertEqual(self.record['files']['provider_core-1.2.3-py3-none-any.whl'], pin['wheel_sha256'])
        bootstrap = runpy.run_path(str(self.root / 'scripts/acquisition-bootstrap.py'))
        bootstrap['verify_snapshot'](self.root / 'bootstrap/acquisition', self.record['acquisition_source_files'])
        self.assertEqual(b'preserve me', (self.root / 'unrelated').read_bytes())

    def test_imports_exact_record_locks_and_bootstrap_and_is_repeatable(self):
        self.run_upgrade()
        self.assert_imported()
        first = self.tree_bytes()
        self.run_upgrade()
        self.assertEqual(first, self.tree_bytes())

    def test_corrupt_artifacts_leave_the_checkout_unchanged(self):
        before = self.tree_bytes()
        for name in (*self.files, self.record_path.name):
            with self.subTest(name=name):
                path = self.bundle / name
                original = path.read_bytes()
                path.write_bytes(original + b'changed')
                try:
                    with self.assertRaises(ValueError):
                        self.run_upgrade()
                    self.assertEqual(before, self.tree_bytes())
                finally:
                    path.write_bytes(original)

    def test_existing_bootstrap_check_rejects_a_bad_issuer_inventory_before_writes(self):
        self.record['acquisition_source_files']['acquisition_tool/owner.sh']['sha256'] = '0' * 64
        raw = json.dumps(self.record).encode()
        self.record_path.write_bytes(raw)
        self.record_hash = hashlib.sha256(raw).hexdigest()
        before = self.tree_bytes()
        with self.assertRaises(ValueError):
            self.run_upgrade()
        self.assertEqual(before, self.tree_bytes())

    def test_interrupted_import_can_be_retried_without_resetting_the_checkout(self):
        real_replace = self.helper['os'].replace
        writes = []

        def interrupted(source, destination):
            writes.append(str(destination))
            if len(writes) == 3:
                raise OSError('injected publication interruption')
            return real_replace(source, destination)

        with patch.object(self.helper['os'], 'replace', side_effect=interrupted):
            with self.assertRaisesRegex(OSError, 'injected'):
                self.run_upgrade()
        self.assertEqual(b'old pin\n', (self.root / 'provider-core-release.json').read_bytes())
        self.run_upgrade()
        self.assert_imported()

    def test_unowned_bootstrap_content_is_not_silently_removed(self):
        (self.root / 'bootstrap/acquisition/operator-note').write_text('keep')
        before = self.tree_bytes()
        with self.assertRaisesRegex(ValueError, 'unowned'):
            self.run_upgrade()
        self.assertEqual(before, self.tree_bytes())

    def test_destination_symlink_is_refused_without_writing_outside_checkout(self):
        outside = Path(self.temporary.name) / 'outside'
        outside.mkdir()
        shutil.rmtree(self.root / 'bootstrap')
        (self.root / 'bootstrap').symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.run_upgrade()
        self.assertEqual([], list(outside.iterdir()))
        self.assertEqual(b'old pin\n', (self.root / 'provider-core-release.json').read_bytes())

    def test_import_waits_for_existing_image_work_before_changing_source(self):
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        real_flock = fcntl.flock
        real_flock(descriptor, fcntl.LOCK_SH)
        entered, finished = threading.Event(), threading.Event()
        failures = []
        before = self.tree_bytes()

        def observed_lock(fd, operation):
            if operation == fcntl.LOCK_EX:
                entered.set()
            return real_flock(fd, operation)

        def import_release():
            try:
                self.run_upgrade()
            except BaseException as error:
                failures.append(error)
            finally:
                finished.set()

        worker = threading.Thread(target=import_release)
        try:
            with patch.object(fcntl, 'flock', side_effect=observed_lock):
                worker.start()
                self.assertTrue(entered.wait(2), msg='SDK import never acquired the existing checkout lock')
                self.assertFalse(finished.is_set())
                self.assertEqual(before, self.tree_bytes())
        finally:
            real_flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual([], failures)
        self.assert_imported()
