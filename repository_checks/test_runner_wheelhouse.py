"""Prove transport capture without authorizing packages or using Docker."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


_SCRIPT = Path("/reviewed-root/scripts/runner-wheelhouse.py")
_SPEC = importlib.util.spec_from_file_location("runner_wheelhouse", _SCRIPT)
wheelhouse = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(wheelhouse)


class RunnerWheelhouseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.root = Path(self.storage.name)
        self.source = self.root / "private wheels"
        self.source.mkdir(mode=0o700)
        self.envelope = self.root / "capture"
        self.envelope.mkdir(mode=0o700)

    def capture(self, source: Path | None = None) -> str:
        return wheelhouse.capture(str(source or self.source), str(self.envelope))

    def test_manifest_bytes_digest_and_context_contents(self) -> None:
        (self.source / "z-1-py3-none-any.whl").write_bytes(b"second")
        (self.source / "a-1-py3-none-any.whl").write_bytes(b"first")
        records = [
            {"filename": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            for name, data in [("a-1-py3-none-any.whl", b"first"), ("z-1-py3-none-any.whl", b"second")]
        ]
        expected = (json.dumps({"files": records, "format": "magnet.runner.wheelhouse.v1"}, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        self.assertEqual(self.capture(), "sha256:" + hashlib.sha256(expected).hexdigest())
        self.assertEqual((self.envelope / "wheelhouse-manifest").read_bytes(), expected)
        captured = self.envelope / "wheelhouse"
        self.assertEqual(sorted(path.name for path in captured.iterdir()), [record["filename"] for record in records])
        self.assertEqual(captured.stat().st_mode & 0o777, 0o700)
        for record in records:
            self.assertEqual((captured / record["filename"]).stat().st_mode & 0o777, 0o444)
        self.assertEqual((self.envelope / "wheelhouse-manifest").stat().st_mode & 0o777, 0o444)

    def test_source_mutation_after_capture_cannot_change_supplied_bytes(self) -> None:
        original = self.source / "one.whl"
        original.write_bytes(b"original")
        mode = original.stat().st_mode
        digest = self.capture()
        original.write_bytes(b"replacement")
        self.assertEqual(original.stat().st_mode, mode)
        self.assertEqual((self.envelope / "wheelhouse/one.whl").read_bytes(), b"original")
        self.assertEqual(digest, "sha256:" + hashlib.sha256((self.envelope / "wheelhouse-manifest").read_bytes()).hexdigest())

    def test_paths_and_enumeration_order_do_not_change_digest(self) -> None:
        (self.source / "b.whl").write_bytes(b"b")
        (self.source / "a.whl").write_bytes(b"a")
        first = self.capture()
        other = self.root / "another"
        other.mkdir(mode=0o700)
        second_source = self.root / "another source"
        second_source.mkdir(mode=0o700)
        (second_source / "a.whl").write_bytes(b"a")
        (second_source / "b.whl").write_bytes(b"b")
        self.assertEqual(first, wheelhouse.capture(str(second_source), str(other)))
        (second_source / "b.whl").write_bytes(b"changed")
        third = self.root / "third"
        third.mkdir(mode=0o700)
        self.assertNotEqual(first, wheelhouse.capture(str(second_source), str(third)))

    def test_omitted_source_has_canonical_empty_manifest(self) -> None:
        expected = b'{"files":[],"format":"magnet.runner.wheelhouse.v1"}\n'
        self.assertEqual(wheelhouse.capture("", str(self.envelope)), "sha256:" + hashlib.sha256(expected).hexdigest())
        self.assertEqual((self.envelope / "wheelhouse-manifest").read_bytes(), expected)
        self.assertEqual(list((self.envelope / "wheelhouse").iterdir()), [])

    def test_noncanonical_and_symbolic_paths_are_rejected(self) -> None:
        alias = self.root / "alias"
        alias.symlink_to(self.source, target_is_directory=True)
        for value in ("relative", str(alias), str(self.source) + "/", str(self.root) + "/./private wheels", str(self.root) + "/missing", "/private\nmarker"):
            with self.subTest(value=value), self.assertRaises(wheelhouse.CaptureRejected):
                wheelhouse.capture(value, str(self.envelope))
        self.assertEqual(list(self.envelope.iterdir()), [])

    def test_directory_owner_and_write_policy(self) -> None:
        self.source.chmod(0o777)
        with self.assertRaisesRegex(wheelhouse.CaptureRejected, "deny non-owner writes"):
            self.capture()
        self.source.chmod(0o700)
        with patch.object(wheelhouse.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(wheelhouse.CaptureRejected, "operator-owned"):
                self.capture()

    def test_unexpected_entries_are_rejected_not_ignored(self) -> None:
        for kind in ("partial", "unicode", "link", "directory", "fifo"):
            with self.subTest(kind=kind):
                if kind == "partial":
                    entry = self.source / "one.whl.part"
                    entry.write_bytes(b"partial")
                elif kind == "unicode":
                    entry = self.source / "é.whl"
                    entry.write_bytes(b"private")
                elif kind == "link":
                    entry = self.source / "link.whl"
                    entry.symlink_to(self.root / "absent")
                elif kind == "directory":
                    entry = self.source / "directory.whl"
                    entry.mkdir()
                else:
                    entry = self.source / "fifo.whl"
                    os.mkfifo(entry)
                with self.assertRaises(wheelhouse.CaptureRejected):
                    self.capture()
                if entry.is_dir():
                    entry.rmdir()
                else:
                    entry.unlink()

    def test_file_count_bound_is_enforced(self) -> None:
        for name in ("one.whl", "two.whl", "three.whl"):
            (self.source / name).write_bytes(b"x")
        with patch.object(wheelhouse, "MAX_FILES", 2):
            with self.assertRaisesRegex(wheelhouse.CaptureRejected, "at most 2 files"):
                self.capture()
        self.assertEqual(list(self.envelope.iterdir()), [])

    def test_empty_oversize_and_writable_wheels_are_rejected(self) -> None:
        original = self.source / "one.whl"
        for data, mode in ((b"", 0o644), (b"12345", 0o644), (b"x", 0o666)):
            with self.subTest(data=data, mode=mode):
                original.write_bytes(data)
                original.chmod(mode)
                destination = self.root / f"copy-{len(data)}"
                with patch.object(wheelhouse, "MAX_FILE_BYTES", 4):
                    with self.assertRaises(wheelhouse.CaptureRejected):
                        wheelhouse._copy_wheel(original, destination, 0)
                self.assertFalse(destination.exists())

    def test_total_byte_bound_and_partial_capture_truth(self) -> None:
        (self.source / "a.whl").write_bytes(b"1234")
        (self.source / "b.whl").write_bytes(b"567")
        with patch.object(wheelhouse, "MAX_TOTAL_BYTES", 6):
            with self.assertRaisesRegex(wheelhouse.CaptureRejected, "total at most"):
                self.capture()
        self.assertEqual((self.envelope / "wheelhouse/a.whl").read_bytes(), b"1234")
        self.assertFalse((self.envelope / "wheelhouse-manifest").exists())
        self.assertEqual((self.source / "b.whl").read_bytes(), b"567")

    def test_stream_growth_hits_actual_byte_bound(self) -> None:
        original = self.source / "one.whl"
        original.write_bytes(b"abc")
        real_fdopen = os.fdopen

        @contextmanager
        def growing_reader(descriptor: int, mode: str):
            with real_fdopen(descriptor, mode) as reader:
                class GrowingReader:
                    appended = False

                    def fileno(self):
                        return reader.fileno()

                    def read(self, count):
                        chunk = reader.read(count)
                        if not self.appended:
                            with original.open("ab") as output:
                                output.write(b"de")
                            self.appended = True
                        return chunk

                yield GrowingReader()

        with patch.object(wheelhouse.os, "fdopen", side_effect=growing_reader), patch.object(wheelhouse, "MAX_FILE_BYTES", 4), patch.object(wheelhouse, "CHUNK_BYTES", 2):
            with self.assertRaisesRegex(wheelhouse.CaptureRejected, "growth exceeded"):
                self.capture()
        self.assertLessEqual((self.envelope / "wheelhouse/one.whl").stat().st_size, 4)
        self.assertFalse((self.envelope / "wheelhouse-manifest").exists())

    def test_open_descriptor_type_and_ownership_are_authoritative(self) -> None:
        original = self.source / "one.whl"
        original.write_bytes(b"x")
        alias = self.source / "alias.whl"
        alias.symlink_to(original)
        with self.assertRaisesRegex(wheelhouse.CaptureRejected, "symbolic link"):
            wheelhouse._copy_wheel(alias, self.root / "copy", 0)
        fifo = self.source / "fifo.whl"
        os.mkfifo(fifo)
        with self.assertRaisesRegex(wheelhouse.CaptureRejected, "regular file"):
            wheelhouse._copy_wheel(fifo, self.root / "copy", 0)
        with patch.object(wheelhouse.os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(wheelhouse.CaptureRejected, "operator-owned"):
                wheelhouse._copy_wheel(original, self.root / "copy", 0)

    def test_capture_destinations_are_fresh(self) -> None:
        self.capture()
        with self.assertRaisesRegex(wheelhouse.CaptureRejected, "unused"):
            self.capture()

    def test_real_cli_filesystem_failure_is_private_and_actionable(self) -> None:
        private_path = self.root / "PRIVATE-SOURCE-MARKER"
        result = subprocess.run([sys.executable, "-P", "-B", str(_SCRIPT), str(private_path), str(self.envelope)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("Cannot capture runner wheels", result.stderr)
        self.assertIn("inspecting a directory", result.stderr)
        self.assertIn("absent", result.stderr)
        self.assertNotIn("PRIVATE-SOURCE-MARKER", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(self.envelope.iterdir()), [])

    def test_real_cli_symlink_loop_never_discloses_the_path(self) -> None:
        private_path = self.root / "PRIVATE-LOOP-MARKER"
        private_path.symlink_to(private_path)
        result = subprocess.run([sys.executable, "-P", "-B", str(_SCRIPT), str(private_path), str(self.envelope)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("symbolic link", result.stderr)
        self.assertNotIn("PRIVATE-LOOP-MARKER", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(self.envelope.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
