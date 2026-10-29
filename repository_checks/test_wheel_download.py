"""Prove partial-pool byte reuse and bad-alias isolation with real offline pip."""

from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import json
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile


class WheelDownloadTests(unittest.TestCase):
    def test_pip_selects_the_locked_wheel_from_a_second_catalog(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('pool', 'stage', 'cache', 'index/simple/probe', 'index/bad', 'index/catalog'):
                (root / name).mkdir(parents=True)
            filename = 'probe-1.0-py3-none-any.whl'
            for directory, marker in (('bad', 'other-source'), ('catalog', 'locked-source')):
                with zipfile.ZipFile(root / 'index' / directory / filename, 'w') as archive:
                    archive.writestr('probe-1.0.dist-info/METADATA', 'Metadata-Version: 2.1\nName: probe\nVersion: 1.0\n')
                    archive.writestr('probe-1.0.dist-info/WHEEL', 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
                    archive.writestr('probe-1.0.dist-info/RECORD', '')
                    archive.writestr('source.txt', marker)
            good = root / 'index/catalog' / filename
            bad = root / 'index/bad' / filename
            good_hash, bad_hash = sha256(good.read_bytes()).hexdigest(), sha256(bad.read_bytes()).hexdigest()
            (root / 'index/simple/probe/index.html').write_text(
                f'<a href="../../bad/{filename}#sha256={bad_hash}">{filename}</a>')
            (root / 'index/catalog/index.html').write_text(
                f'<a href="{filename}#sha256={good_hash}">{filename}</a>')
            (root / 'requirements.lock').write_text(f'probe==1.0 --hash=sha256:{good_hash}\n')
            class Handler(SimpleHTTPRequestHandler):
                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, directory=str(root / 'index')))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                code = '''
from pathlib import Path
import runpy, sys
root = Path(sys.argv[1])
helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
helper['download'].__globals__.update(POOL=root/'pool', STAGE=root/'stage', PIP_CACHE=root/'cache')
helper['download'](sys.executable, root/'requirements.lock', index=sys.argv[2]+'/simple/', catalogs=(sys.argv[2]+'/catalog/',))
'''
                environment = {key: value for key, value in os.environ.items()
                               if key.lower() not in ('http_proxy', 'https_proxy', 'ftp_proxy', 'all_proxy', 'no_proxy')}
                result = subprocess.run([sys.executable, '-I', '-c', code, str(root),
                                         f'http://127.0.0.1:{server.server_port}'],
                                        capture_output=True, text=True, env=environment, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((root / 'stage' / filename).read_bytes(), good.read_bytes())
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_corrupt_cached_sdk_falls_back_to_its_release_without_replacing_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('input', 'pool', 'stage', 'cache', 'release'):
                (root / name).mkdir()
            wheel_name = 'provider_core-0.5.0-py3-none-any.whl'
            wheel = root / 'release' / wheel_name
            with zipfile.ZipFile(wheel, 'w') as archive:
                metadata = 'provider_core-0.5.0.dist-info'
                archive.writestr(f'{metadata}/METADATA', 'Metadata-Version: 2.1\nName: provider-core\nVersion: 0.5.0\n')
                archive.writestr(f'{metadata}/WHEEL', 'Wheel-Version: 1.0\nGenerator: authored-fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
                archive.writestr(f'{metadata}/RECORD', '')
            issued = wheel.read_bytes()
            issued_hash = sha256(issued).hexdigest()
            cached = root / 'pool' / wheel_name
            cached.write_bytes(issued + b'wrong-cache-bytes')
            original = cached.read_bytes()
            inode = cached.stat().st_ino
            lock = f'provider-core==0.5.0 \\\n    --hash=sha256:{issued_hash}\n'.encode()
            (root / 'input' / 'provider-core-install.lock').write_bytes(lock)
            (root / 'input' / 'requirements.lock').write_bytes(b'')
            (root / 'input' / 'provider-core-release.json').write_text(json.dumps({
                'version': '0.5.0', 'wheel_sha256': issued_hash,
                'install_lock_sha256': sha256(lock).hexdigest(),
            }))
            requests = []

            class Handler(SimpleHTTPRequestHandler):
                def do_GET(self):
                    requests.append(self.path)
                    super().do_GET()

                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(('127.0.0.1', 0), partial(Handler, directory=str(root / 'release')))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Only the release host is redirected to this local fixture;
                # the real helper and pip still select the source and check hashes.
                code = '''
from pathlib import Path
import runpy, subprocess, sys
root = Path(sys.argv[1])
release_url = sys.argv[2]
helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
main = helper['main']
namespace = main.__globals__
original_run = subprocess.run
def local_run(command, **options):
    command = list(command)
    if '--index-url' in command:
        command[command.index('--index-url') + 1] = release_url + '/simple/'
    for index, argument in enumerate(command):
        if argument.startswith('provider-core @ https://github.com/'):
            name = argument.split('/')[-1].split('#')[0]
            digest = argument.split('#', 1)[1]
            command[index] = 'provider-core @ ' + release_url + '/' + name + '#' + digest
    return original_run(command, **options)
namespace.update(Path=lambda value: root/'input' if value == '/input' else Path(value),
                 POOL=root/'pool', STAGE=root/'stage', PIP_CACHE=root/'cache')
subprocess.run = local_run
sys.argv = ['download-wheels.py', 'system', 'common']
main()
'''
                environment = {
                    key: value for key, value in os.environ.items()
                    if key.lower() not in ('http_proxy', 'https_proxy', 'ftp_proxy', 'all_proxy', 'no_proxy')
                }
                result = subprocess.run([
                    sys.executable, '-I', '-c', code, str(root),
                    f'http://127.0.0.1:{server.server_port}',
                ], capture_output=True, text=True, env=environment, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(requests.count('/' + wheel_name), 1)
                self.assertEqual(cached.read_bytes(), original)
                self.assertEqual(cached.stat().st_ino, inode)
                staged = root / 'stage' / wheel_name
                self.assertFalse(staged.is_symlink())
                self.assertEqual(staged.read_bytes(), issued)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_acquisition_selects_and_verifies_the_lock_for_its_mode(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        main = helper['main']
        original_path = Path
        for mode in ('common', 'native'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                inputs, stage, pool = (root / name for name in ('input', 'stage', 'pool'))
                for directory in (inputs, stage, pool):
                    directory.mkdir()
                lock_name = 'provider-core-install.lock' if mode == 'common' else 'provider-core-native-install.lock'
                hash_name = 'install_lock_sha256' if mode == 'common' else 'native_install_lock_sha256'
                lock = inputs / lock_name
                lock.write_bytes(b'authored-selected-lock')
                (inputs / 'provider-core-release.json').write_text(json.dumps({
                    'version': '0.5.0', 'wheel_sha256': '1' * 64,
                    hash_name: sha256(lock.read_bytes()).hexdigest(),
                }))
                (inputs / 'Dockerfile.lock').write_text(
                    'ENTRYPOINT ["pip", "--find-links", "https://example.invalid/wheels", '
                    '"--find-links", "https://example.invalid/other-wheels", '
                    '"--index-url", "https://example.invalid/simple"]\n'
                )
                calls = []
                namespace = main.__globals__
                with patch.dict(namespace, {
                    'Path': lambda value: inputs if value == '/input' else original_path(value),
                    'STAGE': stage, 'POOL': pool, 'seed_pool': lambda: None,
                    'download': lambda python, selected, *args, **settings: calls.append((selected, settings)),
                }), patch.object(sys, 'argv', ['download-wheels.py', 'system', mode]), \
                        patch.object(namespace['venv'], 'create'), patch.object(namespace['subprocess'], 'run'):
                    main()
                    self.assertEqual(calls[-1][0], lock)
                    self.assertIn('provider-core @ https://github.com/', calls[-1][1]['direct'])
                    if mode == 'native':
                        native = next(settings for selected, settings in calls if selected.name == 'requirements.lock')
                        self.assertEqual(native['catalogs'], (
                            'https://example.invalid/wheels', 'https://example.invalid/other-wheels'))
                    calls.clear()
                    lock.write_bytes(b'tampered')
                    (stage / '.tmp').rmdir()
                    with self.assertRaises(SystemExit):
                        main()
                    self.assertEqual(calls, [])

    def test_partial_pool_reuses_bytes_and_bad_alias_leaves_original_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("pool", "stage", "cache", "index"):
                (root / name).mkdir()
            pins = []
            for distribution in ("cached_probe", "missing_probe"):
                wheel = root / "index" / f"{distribution}-1.0-py3-none-any.whl"
                with zipfile.ZipFile(wheel, "w") as archive:
                    metadata = f"{distribution}-1.0.dist-info"
                    archive.writestr(f"{metadata}/METADATA", f"Metadata-Version: 2.1\nName: {distribution}\nVersion: 1.0\n")
                    archive.writestr(f"{metadata}/WHEEL", "Wheel-Version: 1.0\nGenerator: authored-fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
                    archive.writestr(f"{metadata}/RECORD", "")
                pins.append(f"{distribution}==1.0 \\\n    --hash=sha256:{sha256(wheel.read_bytes()).hexdigest()}\n")
                page = root / "index" / "simple" / distribution.replace("_", "-")
                page.mkdir(parents=True)
                (page / "index.html").write_text(
                    f'<a href="../../{wheel.name}#sha256={sha256(wheel.read_bytes()).hexdigest()}">{wheel.name}</a>'
                )
            (root / "requirements.lock").write_text("".join(pins))
            cached_name = "cached_probe-1.0-py3-none-any.whl"
            cached_bytes = (root / "index" / cached_name).read_bytes()
            original = root / "pool" / cached_name
            original.write_bytes(cached_bytes)
            original_inode = original.stat().st_ino
            requests = []

            class Handler(SimpleHTTPRequestHandler):
                def do_GET(self):
                    requests.append(self.path)
                    super().do_GET()

                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root / "index")))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.download(root, server.server_port)
                self.assertEqual(requests.count(f"/{cached_name}"), 0)
                self.assertEqual(requests.count("/missing_probe-1.0-py3-none-any.whl"), 1)
                self.assertTrue((root / "stage" / cached_name).is_symlink())
                self.assertEqual(original.read_bytes(), cached_bytes)
                self.assertEqual(original.stat().st_ino, original_inode)

                for path in (root / "stage").iterdir():
                    path.unlink()
                conflicting = cached_bytes + b"authored-hash-conflict"
                original.write_bytes(conflicting)
                self.download(root, server.server_port)
                self.assertEqual(original.read_bytes(), conflicting)
                self.assertEqual(original.stat().st_ino, original_inode)
                self.assertFalse((root / "stage" / cached_name).is_symlink())
                self.assertEqual((root / "stage" / cached_name).read_bytes(), cached_bytes)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def download(self, root, port):
        # Only the container namespace paths change; pip and the source helper run.
        code = """
from pathlib import Path
import runpy
import sys
root = Path(sys.argv[1])
helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
helper['download'].__globals__.update(POOL=root/'pool', STAGE=root/'stage', PIP_CACHE=root/'cache')
helper['seed_pool']()
helper['download'](sys.executable, root/'requirements.lock', index=sys.argv[2])
"""
        environment = {
            key: value for key, value in os.environ.items()
            if key.lower() not in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy")
        }
        result = subprocess.run([
            sys.executable, "-I", "-c", code, str(root), f"http://127.0.0.1:{port}/simple/",
        ], capture_output=True, text=True, env=environment, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
