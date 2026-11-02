"""Prove hash-locked pool reuse and repair behavior with real offline pip."""

from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile


class WheelDownloadTests(unittest.TestCase):
    def test_shared_acquisition_reuses_the_source_lock(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        calls = []
        with tempfile.TemporaryDirectory() as temporary:
            lock = Path(temporary) / 'requirements.lock'
            lock.write_text('locked input')
            tool = Path(temporary) / 'wheelhouse-tool.pyz'
            def run(command, **options):
                calls.append(command)
                return subprocess.CompletedProcess(command, 0)
            with patch.object(helper['shared_acquire'].__globals__['subprocess'], 'run', side_effect=run):
                helper['shared_acquire'](tool, lock, 'https://pypi.org/simple', 'https://example.invalid/core.whl#sha256=' + 'a' * 64)
        self.assertEqual(calls[0][4], 'locate')
        self.assertIn('--source', calls[0])
        self.assertEqual(calls[0][calls[0].index('--pool') + 1], '/pool')
        self.assertEqual(calls[1][4], 'acquire')
        self.assertEqual(calls[1][calls[1].index('--source-lock') + 1], str(lock))
        self.assertEqual(calls[1][calls[1].index('--pool') + 1], '/pool')

    def test_legacy_native_download_repairs_a_corrupt_cached_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('input', 'pool', 'release'):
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
download = helper['download']
namespace = download.__globals__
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
namespace.update(POOL=root/'pool')
subprocess.run = local_run
download(sys.executable, root/'input/provider-core-install.lock', index=release_url + '/simple/',
         direct='provider-core @ ' + release_url + '/provider_core-0.5.0-py3-none-any.whl#sha256=' + sys.argv[3])
'''
                environment = {
                    key: value for key, value in os.environ.items()
                    if key.lower() not in ('http_proxy', 'https_proxy', 'ftp_proxy', 'all_proxy', 'no_proxy')
                }
                result = subprocess.run([
                    sys.executable, '-I', '-c', code, str(root),
                    f'http://127.0.0.1:{server.server_port}', issued_hash,
                ], capture_output=True, text=True, env=environment, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(requests.count('/' + wheel_name), 1)
                self.assertNotEqual(cached.read_bytes(), original)
                self.assertEqual(sha256(cached.read_bytes()).hexdigest(), issued_hash)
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
                inputs, pool = (root / name for name in ('input', 'pool'))
                for directory in (inputs, pool):
                    directory.mkdir()
                lock_name = 'provider-core-install.lock' if mode == 'common' else 'provider-core-native-install.lock'
                hash_name = 'install_lock_sha256' if mode == 'common' else 'native_install_lock_sha256'
                lock = inputs / lock_name
                lock.write_bytes(b'provider-core==0.5.0 \\\n    --hash=sha256:' + b'1' * 64 + b'\n')
                shutil.copy('/reviewed-root/scripts/stage-wheels.py', inputs / 'stage-wheels.py')
                (inputs / 'provider-core-release.json').write_text(json.dumps({
                    'version': '0.5.0', 'wheel_sha256': '1' * 64,
                    hash_name: sha256(lock.read_bytes()).hexdigest(),
                }))
                (inputs / 'Dockerfile.lock').write_text(
                    'ENTRYPOINT ["pip", "--find-links", "https://example.invalid/wheels", '
                    '"--index-url", "https://example.invalid/simple"]\n'
                )
                calls = []
                shared = []
                namespace = main.__globals__
                with patch.dict(namespace, {
                    'Path': lambda value: inputs if value == '/input' else original_path(value),
                    'POOL': pool,
                    'download': lambda python, selected, *args, **settings: calls.append((selected, settings)),
                    'shared_acquire': lambda tool, selected, index, *sources: shared.append((selected, index, sources)),
                }), patch.object(sys, 'argv', ['download-wheels.py', 'system', mode]), \
                        patch.object(namespace['venv'], 'create'), \
                        patch.object(namespace['subprocess'], 'run', return_value=subprocess.CompletedProcess([], 1)) as worker:
                    main()
                    if mode == 'common':
                        self.assertEqual(shared[-1][0], lock)
                        self.assertIn('https://github.com/', shared[-1][2][0])
                    else:
                        self.assertEqual(calls[-1][0], lock)
                        self.assertIn('provider-core @ https://github.com/', calls[-1][1]['direct'])
                    calls.clear()
                    shared.clear()
                    release_path = inputs / 'provider-core-release.json'
                    release = json.loads(release_path.read_text())
                    if mode == 'common':
                        worker.side_effect = [subprocess.CompletedProcess([], 0),
                                              subprocess.CompletedProcess([], 0),
                                              subprocess.CompletedProcess([], -2)]
                        with self.assertRaises(SystemExit) as stopped:
                            main()
                        self.assertEqual(stopped.exception.code, 130)
                        self.assertEqual(shared, [])
                        worker.side_effect = None
                    original_lock = lock.read_bytes()
                    lock.write_bytes(original_lock + b'provider-core==0.4.0 \\\n    --hash=sha256:' + b'3' * 64 + b'\n')
                    release[hash_name] = sha256(lock.read_bytes()).hexdigest()
                    release_path.write_text(json.dumps(release))
                    worker.reset_mock()
                    with self.assertRaises(SystemExit):
                        main()
                    worker.assert_not_called()
                    self.assertEqual(shared, [])
                    lock.write_bytes(original_lock)
                    release[hash_name] = sha256(original_lock).hexdigest()
                    release['wheel_sha256'] = '2' * 64
                    release_path.write_text(json.dumps(release))
                    with self.assertRaises(SystemExit):
                        main()
                    self.assertEqual(calls, [])
                    self.assertEqual(shared, [])
                    release['wheel_sha256'] = '1' * 64
                    release_path.write_text(json.dumps(release))
                    lock.write_bytes(b'tampered')
                    with self.assertRaises(SystemExit):
                        main()
                    self.assertEqual(calls, [])
                    self.assertEqual(shared, [])

    def test_partial_pool_reuses_matching_bytes_and_repairs_a_bad_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("pool", "index"):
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
                self.assertEqual(original.read_bytes(), cached_bytes)
                self.assertEqual(original.stat().st_ino, original_inode)

                requests.clear()
                conflicting = cached_bytes + b"authored-hash-conflict"
                original.write_bytes(conflicting)
                self.download(root, server.server_port)
                self.assertEqual(requests.count(f"/{cached_name}"), 1)
                self.assertEqual(original.read_bytes(), cached_bytes)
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
helper['download'].__globals__.update(POOL=root/'pool')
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
