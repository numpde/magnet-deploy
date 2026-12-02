"""Check the released source closure independently of runtime SDK wheel pins."""

from pathlib import Path
import json
import subprocess
import sys
import unittest


class AcquisitionSourceTests(unittest.TestCase):
    def test_checked_in_source_matches_its_reviewed_pin(self):
        root = Path('/reviewed-root')
        bundle = root / 'make/bootstrap/acquisition'
        subprocess.run([sys.executable, '-I', '-S', '-B', str(bundle / 'acquisition_tool/source_update.py'),
                        'verify', '--source-dir', str(bundle)], check=True, capture_output=True)
        manifest = json.loads((bundle / 'acquisition-manifest.json').read_text())
        pin = json.loads((root / 'make/bootstrap/release.json').read_text())
        self.assertEqual(manifest['release_version'], pin['version'])
