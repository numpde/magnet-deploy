"""Verify provider selection remains tied to its captured release and tool."""

from hashlib import sha256
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest


helper = runpy.run_path('/reviewed-root/scripts/provider-wheel-report.py')


class ProviderWheelReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.context = self.root / 'source'
        (self.context / 'scripts').mkdir(parents=True)
        shutil.copy('/reviewed-root/scripts/stage-wheels.py', self.context / 'scripts/stage-wheels.py')
        self.lock = b'provider-core==0.5.4 \\\n    --hash=sha256:' + b'a' * 64 + b'\n'
        (self.context / 'provider-core-install.lock').write_bytes(self.lock)
        (self.context / 'provider-core-release.json').write_text(json.dumps({
            'version': '0.5.4', 'wheel_sha256': 'a' * 64,
            'install_lock_sha256': sha256(self.lock).hexdigest(),
        }))
        (self.context / 'pyproject.toml').write_text('[project]\ndependencies = ["provider-core[api]==0.5.4"]\n')
        self.selection = self.root / 'selection.json'
        self.entry = {'directory': '.wheelhouse', 'filename': 'provider_core-0.5.4-py3-none-any.whl', 'sha256': 'a' * 64}
        self.selection.write_text(json.dumps([self.entry]))

    def test_selection_requires_release_lock_and_exact_wheel(self):
        helper['verify_selection'](self.context, self.selection)
        (self.context / 'provider-core-install.lock').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection)
        (self.context / 'provider-core-install.lock').write_bytes(self.lock)
        self.selection.write_text(json.dumps([self.entry | {'sha256': 'b' * 64}]))
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection)

    def test_native_selection_requires_native_release_lock_and_exact_wheel(self):
        native_lock = self.context / 'provider-core-native-install.lock'
        native_lock.write_bytes(self.lock)
        release_path = self.context / 'provider-core-release.json'
        release = json.loads(release_path.read_text())
        release['native_install_lock_sha256'] = sha256(self.lock).hexdigest()
        release_path.write_text(json.dumps(release))
        helper['verify_selection'](self.context, self.selection, native=True)
        native_lock.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection, native=True)
        native_lock.write_bytes(self.lock)
        self.selection.write_text(json.dumps([self.entry | {'sha256': 'b' * 64}]))
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection, native=True)

    def test_tool_copy_is_the_verified_pinned_bytes(self):
        pool = self.root / 'pool'
        pool.mkdir()
        original = pool / 'wheelhouse-tool-0.5.7.pyz'
        original.write_bytes(b'qualified tool')
        pin = self.root / 'pin.json'
        pin.write_text(json.dumps({'version': '0.5.7', 'sha256': sha256(original.read_bytes()).hexdigest()}))
        destination = self.root / 'private.pyz'
        helper['capture_tool'](pool, pin, destination)
        original.write_bytes(b'changed')
        self.assertEqual(destination.read_bytes(), b'qualified tool')
        with self.assertRaises(ValueError):
            helper['capture_tool'](pool, pin, self.root / 'bad.pyz')

        script = '/reviewed-root/scripts/provider-wheel-report.py'
        wrong = subprocess.run([sys.executable, '-I', script, 'tool', str(pool), str(pin), str(self.root / 'wrong.pyz')], capture_output=True, text=True)
        self.assertNotEqual(0, wrong.returncode)
        self.assertIn('different bytes', wrong.stderr)
        self.assertIn('packages/wheelhouse', wrong.stderr)
        original.write_bytes(b'qualified tool')
        blocked = subprocess.run([sys.executable, '-I', script, 'tool', str(pool), str(pin), str(destination)], capture_output=True, text=True)
        self.assertNotEqual(0, blocked.returncode)
        self.assertIn('Cannot capture', blocked.stderr)
        self.assertNotIn('packages/wheelhouse', blocked.stderr)


if __name__ == '__main__':
    unittest.main()
