"""Exercise the pinned tool bootstrap against a local HTTP server."""

from functools import partial
import fcntl
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request


class WheelhouseToolAssetTests(unittest.TestCase):
    def test_cached_tool_can_be_read_while_pool_has_shared_reader(self):
        acquire = runpy.run_path('/reviewed-root/scripts/acquire-wheelhouse-tool.py')['acquire']
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool = root / 'pool'
            pool.mkdir()
            payload = b'cached tool'
            (pool / 'wheelhouse-tool-0.5.7.pyz').write_bytes(payload)
            pin = root / 'release.json'
            pin.write_text(json.dumps({'version': '0.5.7', 'sha256': hashlib.sha256(payload).hexdigest()}))
            directory = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)
            fcntl.flock(directory, fcntl.LOCK_SH)
            completed = threading.Event()
            failures = []

            def read_cached():
                try:
                    acquire(pool, pin)
                except Exception as error:
                    failures.append(error)
                finally:
                    completed.set()

            worker = threading.Thread(target=read_cached)
            worker.start()
            try:
                self.assertTrue(completed.wait(5), 'a cached tool should not wait for another pool reader')
            finally:
                os.close(directory)
                worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
            self.assertEqual(failures, [])

    def test_missing_asset_is_downloaded_once_and_conflicts_are_preserved(self):
        helper = runpy.run_path("/reviewed-root/scripts/acquire-wheelhouse-tool.py")
        acquire = helper["acquire"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool = root / "pool"
            pool.mkdir()
            payload = b"reviewed tool asset"
            (root / "asset").write_bytes(payload)
            pin = root / "release.json"
            pin.write_text(json.dumps({"version": "0.5.7", "sha256": hashlib.sha256(payload).hexdigest()}))
            requests = []

            class Handler(SimpleHTTPRequestHandler):
                def do_GET(self):
                    requests.append(self.path)
                    super().do_GET()

                def log_message(self, *args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            opener = urllib.request.build_opener()

            class LocalOpener:
                def open(self, _url, timeout):
                    return opener.open(f"http://127.0.0.1:{server.server_port}/asset", timeout=timeout)

            try:
                with patch.object(urllib.request, "build_opener", return_value=LocalOpener()):
                    failures = []

                    def worker():
                        try:
                            acquire(pool, pin)
                        except Exception as error:
                            failures.append(error)

                    workers = [threading.Thread(target=worker) for _ in range(2)]
                    for worker_thread in workers:
                        worker_thread.start()
                    for worker_thread in workers:
                        worker_thread.join(timeout=10)
                    self.assertFalse(any(worker_thread.is_alive() for worker_thread in workers))
                    self.assertEqual(failures, [])
                    path = pool / "wheelhouse-tool-0.5.7.pyz"
                    inode = path.stat().st_ino
                    acquire(pool, pin)
                    self.assertEqual(requests, ["/asset"])
                    self.assertEqual((path.read_bytes(), path.stat().st_ino), (payload, inode))

                    path.write_bytes(b"conflicting bytes")
                    with self.assertRaisesRegex(ValueError, "preserved"):
                        acquire(pool, pin)
                    self.assertEqual(path.read_bytes(), b"conflicting bytes")
                    self.assertEqual(requests, ["/asset"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_wrong_download_hash_leaves_no_asset_or_partial_file(self):
        helper = runpy.run_path("/reviewed-root/scripts/acquire-wheelhouse-tool.py")
        acquire = helper["acquire"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool = root / "pool"
            pool.mkdir()
            pin = root / "release.json"
            pin.write_text(json.dumps({"version": "0.5.7", "sha256": "0" * 64}))
            source = unittest.mock.MagicMock()
            source.__enter__.return_value = source
            source.read1.side_effect = [b"wrong", b""]
            opener = unittest.mock.MagicMock()
            opener.open.return_value = source
            with patch.object(urllib.request, "build_opener", return_value=opener):
                with self.assertRaisesRegex(ValueError, "differ"):
                    acquire(pool, pin)
            self.assertEqual(list(pool.iterdir()), [])

    def test_interrupted_download_and_http_error_preserve_safe_evidence(self):
        helper = runpy.run_path("/reviewed-root/scripts/acquire-wheelhouse-tool.py")
        acquire = helper["acquire"]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool = root / "pool"
            pool.mkdir()
            pin = root / "release.json"
            pin.write_text(json.dumps({"version": "0.5.7", "sha256": "0" * 64}))
            source = unittest.mock.MagicMock()
            source.__enter__.return_value = source
            source.read1.side_effect = [b"partial", ConnectionResetError()]
            opener = unittest.mock.MagicMock()
            opener.open.return_value = source
            with patch.object(urllib.request, "build_opener", return_value=opener):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    acquire(pool, pin)
            self.assertEqual(list(pool.iterdir()), [])

            opener.open.side_effect = urllib.error.HTTPError(
                "https://example.invalid/secret", 404, "secret", None, None,
            )
            with patch.object(urllib.request, "build_opener", return_value=opener):
                with self.assertRaises(OSError) as error:
                    acquire(pool, pin)
            self.assertIn("HTTP 404", str(error.exception))
            self.assertNotIn("secret", str(error.exception))
            self.assertEqual(list(pool.iterdir()), [])

    def test_https_redirect_cannot_downgrade(self):
        helper = runpy.run_path("/reviewed-root/scripts/acquire-wheelhouse-tool.py")
        with self.assertRaisesRegex(ValueError, "non-HTTPS"):
            helper["HttpsRedirects"]().redirect_request(None, None, 302, "", {}, "http://example.invalid/")
