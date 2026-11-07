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
import zipfile


helper = runpy.run_path('/reviewed-root/scripts/provider-wheel-report.py')


class ProviderWheelReportTests(unittest.TestCase):
    def test_explicit_bundle_wins_over_pool_and_cannot_fall_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool, bundle = root / 'pool', root / 'bundle'
            pool.mkdir()
            bundle.mkdir()

            def wheel(path, name):
                with zipfile.ZipFile(path, 'w') as archive:
                    info = f'{name}-1.0.dist-info'
                    archive.writestr(f'{info}/METADATA', f'Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n')
                    archive.writestr(f'{info}/WHEEL', 'Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
                    archive.writestr(f'{info}/RECORD', '')

            core = bundle / 'testcore-1.0-py3-none-any.whl'
            dependency = pool / 'testdep-1.0-py3-none-any.whl'
            wheel(core, 'testcore')
            core.chmod(0o600)
            wheel(dependency, 'testdep')
            digest = sha256(core.read_bytes()).hexdigest()
            decoy = pool / core.name
            decoy.write_bytes(b'invalid pool decoy')
            (root / 'core.lock').write_text(f'testcore==1.0 \\\n    --hash=sha256:{digest}\n')
            (root / 'dependencies.lock').write_text(f'testdep==1.0 \\\n    --hash=sha256:{sha256(dependency.read_bytes()).hexdigest()}\n')
            report = root / 'report.json'
            command = [sys.executable, '-I', '-m', 'pip', '--isolated', 'install', '--dry-run',
                       '--ignore-installed', '--no-index', '--no-deps', '--no-cache-dir', '--require-hashes',
                       '--find-links', str(pool), '--report', str(report), '-r', str(root / 'core.lock'),
                       '-r', str(root / 'dependencies.lock'), core.as_uri() + '#sha256=' + digest]
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
            origins = [item['download_info']['url'] for item in json.loads(report.read_text())['install']]
            self.assertIn(core.as_uri(), origins)
            self.assertEqual(decoy.read_bytes(), b'invalid pool decoy')
            decoy.write_bytes(core.read_bytes())
            core.write_bytes(b'wrong bundle')
            mismatched = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(mismatched.returncode, 0,
                "EXPECTED REJECTION: a tampered explicit bundle must not fall back to the pool")
            self.assertRegex(mismatched.stdout + mismatched.stderr, r"(?i)(hash|digest|checksum)")
            print("EXPECTED REJECTION [offline pip / tampered explicit bundle]: "
                  "verified hash mismatch", flush=True)
            core.unlink()
            missing = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(missing.returncode, 0,
                "EXPECTED REJECTION: a missing explicit bundle must not fall back to the pool")
            self.assertRegex(missing.stdout + missing.stderr,
                r"(?i)(not found|no such file|does not exist)")
            print("EXPECTED REJECTION [offline pip / missing explicit bundle]: "
                  "verified missing file", flush=True)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.context = self.root / 'source'
        (self.context / 'scripts').mkdir(parents=True)
        (self.context / 'dependencies').mkdir()
        shutil.copy('/reviewed-root/scripts/stage-wheels.py', self.context / 'scripts/stage-wheels.py')
        self.lock = b'provider-core==0.5.4 \\\n    --hash=sha256:' + b'a' * 64 + b'\n'
        (self.context / 'dependencies/provider-core-api.lock').write_bytes(self.lock)
        (self.context / 'dependencies/provider-core-release.json').write_text(json.dumps({
            'files': {
                'provider_core-0.5.4-py3-none-any.whl': 'a' * 64,
                'provider_core-0.5.4-install.lock': sha256(self.lock).hexdigest(),
                'provider_core-0.5.4-native-install.lock': sha256(self.lock).hexdigest(),
                'acquisition-owner-0.5.4.tar.gz': 'b' * 64,
            },
        }))
        (self.context / 'pyproject.toml').write_text('[project]\ndependencies = ["provider-core[api]==0.5.4"]\n')
        self.selection = self.root / 'selection.json'
        self.entry = {'directory': '.wheelhouse', 'filename': 'provider_core-0.5.4-py3-none-any.whl', 'sha256': 'a' * 64}
        self.selection.write_text(json.dumps([self.entry]))

    def test_selection_requires_release_lock_and_exact_wheel(self):
        helper['verify_selection'](self.context, self.selection)
        (self.context / 'dependencies/provider-core-api.lock').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection)
        (self.context / 'dependencies/provider-core-api.lock').write_bytes(self.lock)
        helper['verify_selection'](self.context, self.selection)
        self.selection.write_text(json.dumps([self.entry | {'sha256': 'b' * 64}]))
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection)
        self.selection.write_text(json.dumps([self.entry]))
        helper['verify_selection'](self.context, self.selection)

    def test_native_selection_requires_native_release_lock_and_exact_wheel(self):
        native_lock = self.context / 'dependencies/provider-core-native.lock'
        native_lock.write_bytes(self.lock)
        helper['verify_selection'](self.context, self.selection, native=True)
        native_lock.write_bytes(b'changed')
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection, native=True)
        native_lock.write_bytes(self.lock)
        helper['verify_selection'](self.context, self.selection, native=True)
        self.selection.write_text(json.dumps([self.entry | {'sha256': 'b' * 64}]))
        with self.assertRaises(ValueError):
            helper['verify_selection'](self.context, self.selection, native=True)
        self.selection.write_text(json.dumps([self.entry]))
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
