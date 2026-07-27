"""Prove migration candidate rendering has one honest scratch-I/O boundary."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from magnet_provider_products.default import config_migration
from magnet_provider_products.default.config_migration import (
    E01_DOCUMENT_NAME,
    PROCESS_DOCUMENT_NAME,
    main,
    render_default_config_migration,
)


_V1 = Path("/reviewed-root/config/provider.toml.example").read_bytes()


def _state(path: Path) -> tuple[bytes, int, int, int]:
    facts = path.stat()
    return path.read_bytes(), facts.st_mode, facts.st_ino, facts.st_mtime_ns


def _fixture(root: Path) -> tuple[Path, Path]:
    source, output = root / "provider.toml", root / "output"
    source.write_bytes(_V1)
    output.mkdir()
    return source, output


def _run(source: Path, output: Path) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        status = main([str(source), str(output), "330"])
    return status, stdout.getvalue(), stderr.getvalue()


class DefaultProviderConfigMigrationCliTests(unittest.TestCase):
    def test_writes_exact_private_candidates_without_touching_source(self) -> None:
        with TemporaryDirectory() as temporary:
            source, output = _fixture(Path(temporary))
            before = _state(source)
            status, stdout, stderr = _run(source, output)

            self.assertEqual(status, 0)
            self.assertEqual(stderr, "")
            self.assertEqual(_state(source), before)
            self._assert_output(output)
            self.assertEqual(
                stdout,
                f"migration_source_id={self._bundle().source_id}\n",
            )

    def test_rejects_invalid_source_before_output(self) -> None:
        with TemporaryDirectory() as temporary:
            source, output = _fixture(Path(temporary))
            source.write_bytes(_V1.replace(b"config.v1", b"config.unknown"))
            before = _state(source)

            status, stdout, stderr = _run(source, output)

            self.assertEqual((status, stdout), (2, ""))
            self.assertEqual(stderr, "legacy provider configuration was rejected\n")
            self.assertEqual(_state(source), before)
            self.assertEqual(tuple(output.iterdir()), ())

    def test_rejects_nonempty_scratch_without_replacing_entries(self) -> None:
        with TemporaryDirectory() as temporary:
            source, output = _fixture(Path(temporary))
            conflict = output / E01_DOCUMENT_NAME
            conflict.write_bytes(b"existing")
            before = _state(conflict)

            status, stdout, stderr = _run(source, output)

            self.assertEqual((status, stdout), (2, ""))
            self.assertIn("discard the output directory", stderr)
            self.assertEqual(_state(conflict), before)
            self.assertFalse((output / PROCESS_DOCUMENT_NAME).exists())

    def test_syncs_both_files_then_directory_before_success(self) -> None:
        with TemporaryDirectory() as temporary:
            source, output = _fixture(Path(temporary))
            observed: list[str] = []
            real_fsync = os.fsync

            def observe(descriptor: int) -> None:
                mode = os.fstat(descriptor).st_mode
                observed.append("directory" if stat.S_ISDIR(mode) else "file")
                real_fsync(descriptor)

            with patch.object(config_migration.os, "fsync", side_effect=observe):
                status, stdout, _stderr = _run(source, output)
            self.assertEqual((status, observed), (0, ["file", "file", "directory"]))
            self.assertTrue(stdout.startswith("migration_source_id=sha256:"))

    def test_failure_after_creation_withholds_success_and_requires_discard(self) -> None:
        with TemporaryDirectory() as temporary:
            source, output = _fixture(Path(temporary))
            before = _state(source)
            calls = 0

            def fail_second_file(_descriptor: int) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("fixture file sync failure")

            with patch.object(
                config_migration.os, "fsync", side_effect=fail_second_file
            ):
                status, stdout, stderr = _run(source, output)
            self.assertEqual((status, stdout), (2, ""))
            self.assertIn("discard the output directory", stderr)
            self.assertEqual(_state(source), before)
            self.assertTrue(tuple(output.iterdir()))

    def test_internal_renderer_failure_is_not_input_rejection(self) -> None:
        with TemporaryDirectory() as temporary:
            source, output = _fixture(Path(temporary))
            with patch.object(
                config_migration,
                "_render_decoded",
                side_effect=ValueError("private renderer detail"),
            ):
                status, stdout, stderr = _run(source, output)

            self.assertEqual((status, stdout), (2, ""))
            self.assertEqual(
                stderr,
                "provider configuration migration renderer failed\n",
            )
            self.assertNotIn("private", stderr)

    def test_descriptor_cleanup_does_not_replace_cancellation(self) -> None:
        with patch.object(config_migration.os, "open", return_value=123), patch.object(
            config_migration.os,
            "fchmod",
            side_effect=KeyboardInterrupt,
        ), patch.object(
            config_migration.os,
            "close",
            side_effect=OSError("fixture cleanup failure"),
        ):
            with self.assertRaises(KeyboardInterrupt):
                config_migration._write_one(10, "fixture", b"value")

    def _bundle(self):
        return render_default_config_migration(
            _V1,
            maximum_shutdown_drain_seconds=330,
        )

    def _assert_output(self, output: Path) -> None:
        bundle = self._bundle()
        expected = {
            E01_DOCUMENT_NAME: bundle.e01_document,
            PROCESS_DOCUMENT_NAME: bundle.process_document,
        }
        self.assertEqual(set(path.name for path in output.iterdir()), set(expected))
        for name, value in expected.items():
            path = output / name
            self.assertEqual(path.read_bytes(), value)
            self.assertFalse(path.is_symlink())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
