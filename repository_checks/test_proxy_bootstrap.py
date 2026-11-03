"""Verify cold-start proxy provenance and offline refresh."""

import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


class ProxyBootstrapTests(unittest.TestCase):
    def test_checked_in_snapshot_matches_runtime_pin_offline(self):
        helper = runpy.run_path('/reviewed-root/scripts/proxy-bootstrap.py')
        with patch.object(sys, 'argv', ['proxy-bootstrap']):
            helper['main']()

    def test_refresh_and_offline_check_require_the_same_pinned_source(self):
        helper = runpy.run_path('/reviewed-root/scripts/proxy-bootstrap.py')
        main = helper['main']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / 'provider_core-1.2.3-py3-none-any.whl'
            members = {name: (name + '\n').encode() for name in helper['MEMBERS']}
            with zipfile.ZipFile(wheel, 'w') as archive:
                for name, data in members.items():
                    archive.writestr('provider_core/' + name, data)
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            pin = root / 'pin.json'
            record = root / 'record.json'
            snapshot = root / 'bootstrap/provider_core'
            pin.write_text(json.dumps({'version': '1.2.3', 'source_revision': 'revision', 'wheel_sha256': digest}))
            record.write_text(json.dumps({
                'source_revision': 'revision', 'files': {wheel.name: digest},
                'source_files': {f'src/provider_core/{name}': {
                    'size': len(data), 'sha256': hashlib.sha256(data).hexdigest(),
                } for name, data in members.items()},
            }))
            with patch.dict(main.__globals__, {'PIN': pin, 'RECORD': record, 'SNAPSHOT': snapshot}):
                with patch.object(sys, 'argv', ['proxy-bootstrap', '--wheel', str(wheel)]):
                    main()
                wheel.unlink()
                with patch.object(sys, 'argv', ['proxy-bootstrap']):
                    main()
                    (snapshot / '__init__.py').write_bytes(b'changed')
                    with self.assertRaisesRegex(ValueError, 'differs from the SDK release record'):
                        main()
                    document = json.loads(record.read_text())
                    document['source_revision'] = 'different'
                    record.write_text(json.dumps(document))
                    with self.assertRaisesRegex(ValueError, 'release record differs from the runtime pin'):
                        main()

    def test_refresh_rejects_an_unpinned_wheel_before_writing(self):
        helper = runpy.run_path('/reviewed-root/scripts/proxy-bootstrap.py')
        main = helper['main']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            wheel = root / 'provider_core-1.2.3-py3-none-any.whl'
            wheel.write_bytes(b'wrong wheel')
            pin = root / 'pin.json'
            record = root / 'record.json'
            snapshot = root / 'bootstrap/provider_core'
            pin.write_text(json.dumps({'version': '1.2.3', 'source_revision': 'revision', 'wheel_sha256': '0' * 64}))
            record.write_text(json.dumps({'source_revision': 'revision', 'files': {wheel.name: '0' * 64}}))
            with patch.dict(main.__globals__, {'PIN': pin, 'RECORD': record, 'SNAPSHOT': snapshot}), \
                    patch.object(sys, 'argv', ['proxy-bootstrap', '--wheel', str(wheel)]):
                with self.assertRaisesRegex(ValueError, 'does not match the pinned SDK release'):
                    main()
            self.assertFalse(snapshot.exists())
