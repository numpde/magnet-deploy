"""Prove partial-pool byte reuse and bad-alias isolation with real offline pip."""

from functools import partial
from hashlib import sha256
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile


class WheelDownloadTests(unittest.TestCase):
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
