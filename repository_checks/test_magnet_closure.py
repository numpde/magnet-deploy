"""Preserve reviewed scientific closure identity and publication recovery."""

import hashlib
import os
from pathlib import Path
import subprocess
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from make.closure import admit_installed, prepare_closure, publish_closure


class ScientificClosureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.closure_fixture_directory = self.enterContext(TemporaryDirectory())
        self.repository_root = Path(self.closure_fixture_directory)
        self.model_root = self.repository_root / 'model'

        self.model_root.mkdir()
        self.operation_run = self.repository_root / 'run'

        (self.operation_run / 'inputs').mkdir(parents=True)
        self.source_manifest = b'%s  magnet/resource.py\n' % hashlib.sha256(b'new source\n').hexdigest().encode()

        (self.model_root / 'magnet-closure.sha256').write_bytes(self.source_manifest)
        (self.model_root / 'magnet_closure.paths').write_text('resource.py\n')
        self.upstream_directory = self.repository_root / 'upstream'

        (self.upstream_directory / 'src/magnet').mkdir(parents=True)
        (self.upstream_directory / 'src/magnet/resource.py').write_bytes(b'new source\n')
        subprocess.run(['git', 'init', '-q', str(self.upstream_directory)], check=True)
        subprocess.run(['git', '-C', str(self.upstream_directory), 'add', '.'], check=True)

        subprocess.run(
            [
                'git',
                '-C',
                str(self.upstream_directory),
                '-c',
                'user.name=Scientific fixture',
                '-c',
                'user.email=fixture@example.invalid',
                'commit',
                '-qm',
                'Scientific fixture',
            ],
            check=True,
        )

        scientific_revision = (
            subprocess.check_output(['git', '-C', str(self.upstream_directory), 'rev-parse', 'HEAD']).decode().strip()
        )

        closure_content = f'100644 {hashlib.sha256(b"new source\n").hexdigest()} resource.py\n'.encode()

        self.closure_selection = {
            'MODEL_ROOT': str(self.model_root),
            'REVISION': scientific_revision,
            'FETCH_REF': 'main',
            'SOURCE_MANIFEST_PATH': str(self.model_root / 'magnet-closure.sha256'),
            'EXPECTED_MANIFEST_SHA256': hashlib.sha256(self.source_manifest).hexdigest(),
            'EXPECTED_SHA256': hashlib.sha256(closure_content).hexdigest(),
        }

        self.enterContext(patch.dict(os.environ, MAGNET_DIR=str(self.upstream_directory)))

    def test_reviewed_source_identity_and_extra_leaf_refusal(self) -> None:
        prepare_closure(self.operation_run, '--write', self.closure_selection)
        publish_closure(self.operation_run, self.closure_selection)
        admit_installed(self.model_root, self.source_manifest)
        (self.model_root / 'magnet/extra.py').write_text('extra')

        with self.assertRaisesRegex(ValueError, 'leaf inventory'):
            admit_installed(self.model_root, self.source_manifest)

    def test_write_derives_the_new_manifest_instead_of_reusing_the_previous_release(self) -> None:
        (self.model_root / 'magnet-closure.sha256').write_text('previous release manifest\n')
        prepare_closure(self.operation_run, '--write', self.closure_selection)
        self.assertEqual(self.source_manifest, (self.operation_run / 'inputs/magnet-closure.sha256').read_bytes())

    def test_wrong_scientific_identity_never_publishes(self) -> None:
        self.closure_selection['EXPECTED_SHA256'] = '0' * 64

        with self.assertRaisesRegex(ValueError, 'scientific closure'):
            prepare_closure(self.operation_run, '--write', self.closure_selection)

        self.assertFalse((self.model_root / 'magnet').exists())

    def test_preinstall_failure_restores_the_predecessor(self) -> None:
        installed_closure = self.model_root / 'magnet'

        installed_closure.mkdir()
        (installed_closure / 'resource.py').write_bytes(b'old source\n')
        prepare_closure(self.operation_run, '--write', self.closure_selection)
        prepared_closure = self.operation_run / 'inputs/upstream/src/magnet'

        shutil.rmtree(prepared_closure)

        with self.assertRaises(OSError):
            publish_closure(self.operation_run, self.closure_selection)

        self.assertEqual(b'old source\n', (installed_closure / 'resource.py').read_bytes())

    def test_postcommit_cleanup_failure_keeps_the_verified_new_source(self) -> None:
        installed_closure = self.model_root / 'magnet'

        installed_closure.mkdir()
        (installed_closure / 'resource.py').write_bytes(b'old source\n')
        prepare_closure(self.operation_run, '--write', self.closure_selection)

        with patch(
            'make.closure.shutil.rmtree',
            autospec=True,
            side_effect=OSError('Fixture refuses predecessor cleanup')
        ):
            with self.assertRaises(OSError):
                publish_closure(self.operation_run, self.closure_selection)

        admit_installed(self.model_root, self.source_manifest)
        self.assertTrue((self.model_root / 'magnet.old/resource.py').exists())
