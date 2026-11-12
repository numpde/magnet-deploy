"""Check the released source closure independently of runtime SDK wheel pins."""

from pathlib import Path
import runpy
import unittest


class AcquisitionSourceTests(unittest.TestCase):
    def test_checked_in_source_matches_its_reviewed_pin(self):
        root = Path('/reviewed-root')
        bundle = root / 'bootstrap/acquisition'
        updater = runpy.run_path(str(bundle / 'acquisition_tool/source_update.py'))
        manifest = updater['verify'](bundle)
        pin = updater['read_pin'](root / 'requirements.provider-tools-source.json')
        self.assertEqual(manifest['release_version'], pin['version'])
