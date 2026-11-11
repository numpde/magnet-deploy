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


def _release_record(archive_sha256, entries):
    return {
        'source_revision': 'a' * 40,
        'files': {
            'provider_core-1.2.3-py3-none-any.whl': '0' * 64,
            'provider_core-1.2.3-install.lock': '1' * 64,
            'provider_core-1.2.3-native-install.lock': '2' * 64,
            'acquisition-owner-1.2.3.tar.gz': archive_sha256,
        },
        'acquisition_source_files': entries,
    }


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
            shutil.copyfile('/reviewed-root/scripts/stage-wheels.py', root / 'scripts/stage-wheels.py')
            record = root / 'dependencies/provider-core-release.json'
            for content, expected in (('{', 'not valid JSON'), ('{}', 'no artifact mapping')):
                with self.subTest(content=content):
                    record.write_text(content)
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
            shutil.copyfile('/reviewed-root/scripts/stage-wheels.py', root / 'scripts/stage-wheels.py')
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
                    (root / 'dependencies/provider-core-release.json').write_text(json.dumps(_release_record(
                        digest, {'acquisition_tool/owner.sh': {
                            'size': 0, 'sha256': hashlib.sha256(b'').hexdigest(), 'mode': 0o644,
                        }},
                    )))
                    result = subprocess.run([sys.executable, '-B', str(script), '--archive', str(archive),
                                             '--issuer', str(root / 'dependencies/provider-core-release.json')],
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
            record = root / 'record.json'
            snapshot = root / 'bootstrap/acquisition'
            record.write_text(json.dumps(_release_record(
                digest, {name: {
                    'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'mode': 0o644,
                } for name, data in files.items()},
            )))
            incoming = root / 'incoming.json'
            incoming.write_bytes(record.read_bytes())
            with patch.dict(main.__globals__, {'RECORD': record, 'SNAPSHOT': snapshot}):
                with patch.object(sys, 'argv', ['acquisition-bootstrap', '--archive', str(archive), '--issuer', str(incoming)]):
                    main()
                    (snapshot / 'acquisition_tool/owner.sh').write_bytes(b'old version')
                    with self.assertRaisesRegex(ValueError, 'differs from the SDK release record'):
                        main()
                    self.assertEqual(b'old version', (snapshot / 'acquisition_tool/owner.sh').read_bytes())
                    (snapshot / 'acquisition_tool/owner.sh').write_bytes(files['acquisition_tool/owner.sh'])
                    main()
                    cache = snapshot / 'linux_idmap/__pycache__' / f'__init__.{sys.implementation.cache_tag}.pyc'
                    cache.parent.mkdir()
                    cache.write_bytes(b'generated bytecode')
                    unexpected = snapshot / 'unexpected'
                    unexpected.write_bytes(b'keep')
                    with self.assertRaisesRegex(ValueError, 'differ from the release inventory'):
                        main()
                    self.assertEqual(cache.read_bytes(), b'generated bytecode')
                    unexpected.unlink()
                    main()
                    self.assertFalse(cache.exists())
                    linked = snapshot / 'acquisition_tool/owner.sh'
                    linked.unlink()
                    outside = root / 'outside'
                    outside.write_bytes(files['acquisition_tool/owner.sh'])
                    os.link(outside, linked)
                    main()
                    self.assertEqual(outside.read_bytes(), files['acquisition_tool/owner.sh'])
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
            record = root / 'record.json'
            snapshot = root / 'bootstrap/acquisition'
            record.write_text(json.dumps(_release_record(
                '1' * 64, {'acquisition_tool/owner.sh': {'size': 0, 'sha256': '2' * 64, 'mode': 0o644}},
            )))
            with patch.dict(main.__globals__, {'RECORD': record, 'SNAPSHOT': snapshot}), \
                    patch.object(sys, 'argv', ['acquisition-bootstrap', '--archive', str(archive), '--issuer', str(record)]):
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
            record = root / 'record.json'
            snapshot = root / 'bootstrap/acquisition'
            record.write_text(json.dumps(_release_record(
                digest, {'acquisition_tool/owner.sh': {
                    'size': 0, 'sha256': hashlib.sha256(b'').hexdigest(), 'mode': 0o644,
                }},
            )))
            with patch.dict(main.__globals__, {'RECORD': record, 'SNAPSHOT': snapshot}), \
                    patch.object(sys, 'argv', ['acquisition-bootstrap', '--archive', str(archive), '--issuer', str(record)]):
                with self.assertRaisesRegex(ValueError, 'archive differs from the release inventory'):
                    main()
            self.assertFalse(snapshot.exists())

    def test_refresh_transaction_preserves_old_authority_and_reports_committed_cleanup(self):
        helper = runpy.run_path('/reviewed-root/scripts/acquisition-bootstrap.py')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            snapshot = root / 'bootstrap/acquisition'
            member = snapshot / 'acquisition_tool/owner.sh'
            member.parent.mkdir(parents=True)
            member.write_bytes(b'old owner\n')
            obsolete = snapshot / 'removed.py'
            obsolete.write_bytes(b'old member\n')
            cache = snapshot / '__pycache__' / f'removed.{sys.implementation.cache_tag}.pyc'
            cache.parent.mkdir()
            cache.write_bytes(b'generated bytecode')
            old_files = {'acquisition_tool/owner.sh': b'old owner\n', 'removed.py': b'old member\n'}
            old_record = _release_record('a' * 64, {name: {
                'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'mode': 0o644,
            } for name, data in old_files.items()})
            record = root / 'record.json'
            old_bytes = json.dumps(old_record).encode()
            record.write_bytes(old_bytes)
            archive = root / 'acquisition-owner-1.2.3.tar.gz'
            data = b'new owner\n'
            with tarfile.open(archive, 'w:gz') as output:
                entry = tarfile.TarInfo('acquisition_tool/owner.sh')
                entry.mode, entry.size = 0o644, len(data)
                output.addfile(entry, io.BytesIO(data))
            new_record = _release_record(hashlib.sha256(archive.read_bytes()).hexdigest(), {
                'acquisition_tool/owner.sh': {
                    'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'mode': 0o644,
                }})
            new_bytes = json.dumps(new_record).encode()
            refresh = helper['refresh']
            for mutation in ('execute', 'directory'):
                with self.subTest(mutation=mutation):
                    local = snapshot / 'local-directory'
                    if mutation == 'execute':
                        member.chmod(0o755)
                    else:
                        local.mkdir()
                    with self.assertRaises(ValueError):
                        refresh(archive, snapshot, record, new_bytes)
                    self.assertEqual(b'old owner\n', member.read_bytes())
                    self.assertEqual(old_bytes, record.read_bytes())
                    self.assertEqual(b'generated bytecode', cache.read_bytes())
                    member.chmod(0o644)
                    if local.exists():
                        local.rmdir()
            with patch.object(os, 'replace', side_effect=OSError('issuer publication failed')):
                with self.assertRaisesRegex(OSError, 'issuer publication failed'):
                    refresh(archive, snapshot, record, new_bytes)
            self.assertEqual(old_bytes, record.read_bytes())
            self.assertEqual(b'old owner\n', member.read_bytes())
            self.assertEqual(b'old member\n', obsolete.read_bytes())
            self.assertEqual(b'generated bytecode', cache.read_bytes())
            self.assertFalse(list(snapshot.parent.glob('.acquisition-*')))
            with patch.object(shutil, 'rmtree', side_effect=OSError('backup cleanup failed')):
                with self.assertRaisesRegex(ValueError, 'replacement published; cannot remove previous snapshot') as raised:
                    refresh(archive, snapshot, record, new_bytes)
            self.assertEqual('backup cleanup failed', str(raised.exception.__cause__))
            self.assertEqual(new_bytes, record.read_bytes())
            self.assertEqual(data, member.read_bytes())
            self.assertFalse(obsolete.exists())
            self.assertFalse(cache.exists())
            backups = list(snapshot.parent.glob('.acquisition-previous-*'))
            self.assertEqual(1, len(backups))
            helper['verify_snapshot'](backups[0], old_record['acquisition_source_files'], allow_generated_bytecode=True)
