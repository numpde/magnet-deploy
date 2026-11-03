"""Check the complete cold-start owner against its released inventory."""

import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch


class AcquisitionBootstrapTests(unittest.TestCase):
    def test_checked_in_owner_matches_the_pinned_release_offline(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        with patch.object(sys, 'argv', ['acquisition-bootstrap']):
            helper['main']()

    def test_release_inventory_rejects_an_empty_member_path(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        with self.assertRaisesRegex(ValueError, 'member path is invalid'):
            helper['inventory']({'acquisition_source_files': {'.': {}}})

    def test_cli_reports_bad_release_metadata_without_a_traceback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'scripts').mkdir()
            (root / 'dependencies').mkdir()
            script = root / 'scripts/acquisition-bootstrap.py'
            shutil.copyfile('/reviewed-root/scripts/acquisition-bootstrap.py', script)
            pin = root / 'provider-core-release.json'
            (root / 'dependencies/provider-core-release.json').write_text('{}')
            for content, expected in (('{', 'not valid JSON'), ('{}', 'required release pin')):
                with self.subTest(content=content):
                    pin.write_text(content)
                    result = subprocess.run([sys.executable, '-B', str(script)], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(expected, result.stderr)
                    self.assertNotIn('Traceback', result.stderr)

    def test_cli_reports_a_malformed_pinned_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'scripts').mkdir()
            (root / 'dependencies').mkdir()
            script = root / 'scripts/acquisition-bootstrap.py'
            shutil.copyfile('/reviewed-root/scripts/acquisition-bootstrap.py', script)
            archive = root / 'acquisition-owner-1.2.3.tar.gz'
            with tarfile.open(archive, 'w:gz') as stream:
                member = tarfile.TarInfo('acquisition_tool/owner.sh')
                member.size = 0
                stream.addfile(member, io.BytesIO())
            truncated = archive.read_bytes()[:-20]
            for content in (b'not an archive', truncated):
                with self.subTest(content=content[:8]):
                    archive.write_bytes(content)
                    digest = hashlib.sha256(content).hexdigest()
                    (root / 'provider-core-release.json').write_text(json.dumps({
                        'version': '1.2.3', 'source_revision': 'revision', 'wheel_sha256': '0' * 64,
                        'acquisition_bundle_sha256': digest,
                    }))
                    (root / 'dependencies/provider-core-release.json').write_text(json.dumps({
                        'source_revision': 'revision',
                        'files': {'provider_core-1.2.3-py3-none-any.whl': '0' * 64, archive.name: digest},
                        'acquisition_source_files': {'acquisition_tool/owner.sh': {'size': 0, 'sha256': hashlib.sha256(b'').hexdigest(), 'mode': 0o644}},
                    }))
                    result = subprocess.run([sys.executable, '-B', str(script), '--archive', str(archive)],
                                            capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn('not a readable gzip archive', result.stderr)
                    self.assertNotIn('Traceback', result.stderr)

    def test_changed_inventory_or_executable_bits_are_rejected(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        with tempfile.TemporaryDirectory() as temporary:
            snapshot = Path(temporary) / 'acquisition'
            member = snapshot / 'acquisition_tool/owner.sh'
            member.parent.mkdir(parents=True)
            member.write_bytes(b'owner\n')
            member.chmod(0o644)
            entries = {'acquisition_tool/owner.sh': {
                'size': 6, 'sha256': hashlib.sha256(b'owner\n').hexdigest(), 'mode': 0o644,
            }}
            helper['verify_snapshot'](snapshot, entries)
            member.chmod(0o664)
            helper['verify_snapshot'](snapshot, entries)
            member.chmod(0o755)
            with self.assertRaisesRegex(ValueError, 'wrong executable bits'):
                helper['verify_snapshot'](snapshot, entries)
            member.chmod(0o644)
            (snapshot / 'unexpected').write_bytes(b'extra')
            with self.assertRaisesRegex(ValueError, 'differ from the release inventory'):
                helper['verify_snapshot'](snapshot, entries)

    def test_refresh_and_offline_check_bind_every_owner_file(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        main = helper['main']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'acquisition-owner-1.2.3.tar.gz'
            files = {'acquisition_tool/owner.sh': b'owner\n', 'linux_idmap/__init__.py': b'identity\n'}
            with tarfile.open(archive, 'w:gz') as stream:
                for name, data in files.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    member.mode = 0o644
                    stream.addfile(member, io.BytesIO(data))
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            pin = root / 'pin.json'
            record = root / 'record.json'
            snapshot = root / 'bootstrap/acquisition'
            pin.write_text(json.dumps({'version': '1.2.3', 'source_revision': 'revision',
                                       'wheel_sha256': '0' * 64, 'acquisition_bundle_sha256': digest}))
            record.write_text(json.dumps({
                'source_revision': 'revision',
                'files': {'provider_core-1.2.3-py3-none-any.whl': '0' * 64, archive.name: digest},
                'acquisition_source_files': {name: {
                    'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'mode': 0o644,
                } for name, data in files.items()},
            }))
            with patch.dict(main.__globals__, {'PIN': pin, 'RECORD': record, 'SNAPSHOT': snapshot}):
                with patch.object(sys, 'argv', ['acquisition-bootstrap', '--archive', str(archive)]):
                    main()
                    (snapshot / 'acquisition_tool/owner.sh').write_bytes(b'old version')
                    main()
                    cache = snapshot / 'linux_idmap/__pycache__' / f'__init__.{sys.implementation.cache_tag}.pyc'
                    cache.parent.mkdir()
                    cache.write_bytes(b'generated bytecode')
                    unexpected = snapshot / 'unexpected'
                    unexpected.write_bytes(b'keep')
                    with self.assertRaisesRegex(ValueError, 'contains files outside the new release'):
                        main()
                    self.assertEqual(cache.read_bytes(), b'generated bytecode')
                    unexpected.unlink()
                    main()
                    self.assertFalse(cache.exists())
                    linked = snapshot / 'acquisition_tool/owner.sh'
                    linked.unlink()
                    outside = root / 'outside'
                    outside.write_bytes(b'preserved')
                    os.link(outside, linked)
                    main()
                    self.assertEqual(outside.read_bytes(), b'preserved')
                archive.unlink()
                with patch.object(sys, 'argv', ['acquisition-bootstrap']):
                    main()
                    (snapshot / 'linux_idmap/__init__.py').write_bytes(b'changed')
                    with self.assertRaisesRegex(ValueError, 'differs from the SDK release record'):
                        main()

    def test_unpinned_archive_does_not_publish_a_snapshot(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        main = helper['main']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'acquisition-owner-1.2.3.tar.gz'
            archive.write_bytes(b'wrong')
            pin, record = root / 'pin.json', root / 'record.json'
            snapshot = root / 'bootstrap/acquisition'
            pin.write_text(json.dumps({'version': '1.2.3', 'source_revision': 'revision',
                                       'wheel_sha256': '0' * 64, 'acquisition_bundle_sha256': '1' * 64}))
            record.write_text(json.dumps({'source_revision': 'revision',
                'files': {'provider_core-1.2.3-py3-none-any.whl': '0' * 64, archive.name: '1' * 64},
                'acquisition_source_files': {'acquisition_tool/owner.sh': {'size': 0, 'sha256': '2' * 64, 'mode': 0o644}}}))
            with patch.dict(main.__globals__, {'PIN': pin, 'RECORD': record, 'SNAPSHOT': snapshot}), \
                    patch.object(sys, 'argv', ['acquisition-bootstrap', '--archive', str(archive)]):
                with self.assertRaisesRegex(ValueError, 'does not match the pinned SDK release'):
                    main()
            self.assertFalse(snapshot.exists())

    def test_archive_mode_must_match_the_release_inventory(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        main = helper['main']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / 'acquisition-owner-1.2.3.tar.gz'
            with tarfile.open(archive, 'w:gz') as stream:
                member = tarfile.TarInfo('acquisition_tool/owner.sh')
                member.size = 0
                member.mode = 0o755
                stream.addfile(member, io.BytesIO())
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            pin, record = root / 'pin.json', root / 'record.json'
            snapshot = root / 'bootstrap/acquisition'
            pin.write_text(json.dumps({'version': '1.2.3', 'source_revision': 'revision',
                                       'wheel_sha256': '0' * 64, 'acquisition_bundle_sha256': digest}))
            record.write_text(json.dumps({'source_revision': 'revision',
                'files': {'provider_core-1.2.3-py3-none-any.whl': '0' * 64, archive.name: digest},
                'acquisition_source_files': {'acquisition_tool/owner.sh': {
                    'size': 0, 'sha256': hashlib.sha256(b'').hexdigest(), 'mode': 0o644,
                }}}))
            with patch.dict(main.__globals__, {'PIN': pin, 'RECORD': record, 'SNAPSHOT': snapshot}), \
                    patch.object(sys, 'argv', ['acquisition-bootstrap', '--archive', str(archive)]):
                with self.assertRaisesRegex(ValueError, 'archive differs from the release inventory'):
                    main()
            self.assertFalse(snapshot.exists())
