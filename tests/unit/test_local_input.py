"""Prove bounded local-file snapshots are mechanical and path-free."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet_provider.local_input import (
    LocalDocumentSpec,
    LocalInputFailureReason,
    LocalInputSnapshotError,
    read_bounded_regular_file,
    read_ordered_bounded_regular_files,
)


class LocalInputSnapshotTests(unittest.TestCase):
    def test_document_spec_requires_absolute_bounded_input(self) -> None:
        spec = LocalDocumentSpec(Path("/run/config/input.toml"), 1024)

        self.assertEqual(spec.path, Path("/run/config/input.toml"))
        self.assertEqual(spec.maximum_bytes, 1024)
        for path, maximum in ((Path("relative"), 1), (Path("/input"), 0)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                LocalDocumentSpec(path, maximum)

    def test_reads_empty_and_exact_limit_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            for raw in (b"", b"exact"):
                path.write_bytes(raw)
                self.assertEqual(
                    read_bounded_regular_file(path, maximum_bytes=5),
                    raw,
                )

    def test_rejects_oversized_file_with_closed_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"oversized")

            with self.assertRaises(LocalInputSnapshotError) as raised:
                read_bounded_regular_file(path, maximum_bytes=5)

        self.assertIs(raised.exception.reason, LocalInputFailureReason.TOO_LARGE)

    def test_rejects_missing_symlink_and_directory_with_closed_reasons(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            target.write_bytes(b"secret")
            linked = root / "linked"
            linked.symlink_to(target)
            cases = (
                (root / "missing", LocalInputFailureReason.UNREADABLE),
                (linked, LocalInputFailureReason.UNREADABLE),
                (root, LocalInputFailureReason.NOT_REGULAR),
            )
            for path, reason in cases:
                with self.subTest(kind=path.name):
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        read_bounded_regular_file(path, maximum_bytes=16)
                    self.assertIs(raised.exception.reason, reason)
                    self.assertNotIn(str(path), str(raised.exception))
                    self.assertNotIn(str(path), repr(raised.exception))

    def test_nonblocking_flag_and_preopened_fifo_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fifo = Path(temporary) / "fifo"
            os.mkfifo(fifo)
            descriptor = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)

            with patch(
                "magnet_provider.local_input._open_file",
                return_value=descriptor,
            ):
                with self.assertRaises(LocalInputSnapshotError) as raised:
                    read_bounded_regular_file(fifo, maximum_bytes=16)

        self.assertIs(raised.exception.reason, LocalInputFailureReason.NOT_REGULAR)

    def test_open_uses_the_exact_nonblocking_leaf_flags(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"input")
            open_file = os.open

            with patch("magnet_provider.local_input.os.open", wraps=open_file) as call:
                read_bounded_regular_file(path, maximum_bytes=16)

        expected = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        self.assertEqual(call.call_args.args, (path, expected))

    def test_path_replacement_cannot_redirect_an_open_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"opened")
            original_fstat = os.fstat

            def replace_path(descriptor: int) -> os.stat_result:
                path.rename(path.with_name("opened"))
                path.write_bytes(b"replacement")
                return original_fstat(descriptor)

            with patch("magnet_provider.local_input.os.fstat", replace_path):
                raw = read_bounded_regular_file(path, maximum_bytes=16)

        self.assertEqual(raw, b"opened")

    def test_closes_descriptor_when_file_status_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"input")
            descriptors: list[int] = []
            original_open = os.open

            def capture_open(*args: object, **kwargs: object) -> int:
                descriptor = original_open(*args, **kwargs)
                descriptors.append(descriptor)
                return descriptor

            with patch(
                "magnet_provider.local_input.os.open", capture_open
            ), patch("magnet_provider.local_input.os.fstat", side_effect=OSError):
                with self.assertRaises(LocalInputSnapshotError):
                    read_bounded_regular_file(path, maximum_bytes=16)

            with self.assertRaises(OSError):
                os.fstat(descriptors[0])

    def test_closes_source_when_read_fails(self) -> None:
        source = _FailingSource()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"input")

            with patch(
                "magnet_provider.local_input.os.fdopen",
                side_effect=source.attach,
            ):
                with self.assertRaises(LocalInputSnapshotError) as raised:
                    read_bounded_regular_file(path, maximum_bytes=16)

        self.assertIs(raised.exception.reason, LocalInputFailureReason.UNREADABLE)
        self.assertTrue(source.closed)

    def test_close_failure_does_not_replace_the_read_failure(self) -> None:
        read_error = RuntimeError("read sentinel")
        source = _FailingSource(
            read_error=read_error,
            close_error=OSError("close sentinel"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"input")

            with patch(
                "magnet_provider.local_input.os.fdopen",
                side_effect=source.attach,
            ):
                with self.assertRaises(RuntimeError) as raised:
                    read_bounded_regular_file(path, maximum_bytes=16)

        self.assertIs(raised.exception, read_error)

    def test_close_failure_after_a_read_is_classified(self) -> None:
        source = _CloseFailingSource(close_error=OSError())
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"input")

            with patch(
                "magnet_provider.local_input.os.fdopen",
                side_effect=source.attach,
            ):
                with self.assertRaises(LocalInputSnapshotError) as raised:
                    read_bounded_regular_file(path, maximum_bytes=16)

        self.assertIs(raised.exception.reason, LocalInputFailureReason.UNREADABLE)

    def test_outer_exception_does_not_hide_a_local_close_failure(self) -> None:
        source = _CloseFailingSource(close_error=OSError())
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input"
            path.write_bytes(b"input")

            try:
                raise RuntimeError("outer")
            except RuntimeError:
                with patch(
                    "magnet_provider.local_input.os.fdopen",
                    side_effect=source.attach,
                ):
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        read_bounded_regular_file(path, maximum_bytes=16)

        self.assertIs(raised.exception.reason, LocalInputFailureReason.UNREADABLE)

    def test_rejects_invalid_arguments_before_open(self) -> None:
        for path, maximum_bytes in (
            ("input", 1),
            (Path("input"), True),
            (Path("input"), 0),
        ):
            with self.subTest(path=path, maximum_bytes=maximum_bytes):
                with patch("magnet_provider.local_input.os.open") as open_file:
                    with self.assertRaises((TypeError, ValueError)):
                        read_bounded_regular_file(  # type: ignore[arg-type]
                            path,
                            maximum_bytes=maximum_bytes,
                        )
                    open_file.assert_not_called()


class LocalDirectorySnapshotTests(unittest.TestCase):
    def test_returns_selected_bytes_in_lexical_name_order(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "20-second.toml").write_bytes(b"second")
            (directory / "10-first.toml").write_bytes(b"first")
            (directory / "ignored.txt").write_bytes(b"ignored")
            (directory / "ignored.TOML").write_bytes(b"ignored")

            snapshot = _read_directory(directory)

        self.assertEqual(snapshot, (b"first", b"second"))

    def test_enforces_total_and_selected_entry_bounds(self) -> None:
        cases = (
            (2, 4, LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES),
            (3, 1, LocalInputFailureReason.TOO_MANY_SELECTED_FILES),
            (2, 1, LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES),
        )
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "one.toml").write_bytes(b"one")
            (directory / "two.toml").write_bytes(b"two")
            (directory / "ignored").write_bytes(b"ignored")

            for maximum_entries, maximum_files, reason in cases:
                with self.subTest(reason=reason.value):
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        _read_directory(
                            directory,
                            maximum_entries=maximum_entries,
                            maximum_files=maximum_files,
                        )
                    self.assertIs(raised.exception.reason, reason)

    def test_rejects_directory_symlink_and_non_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "directory"
            directory.mkdir()
            linked = root / "linked"
            linked.symlink_to(directory, target_is_directory=True)
            regular = root / "regular"
            regular.write_bytes(b"input")

            for candidate in (linked, regular):
                with self.subTest(candidate=candidate.name):
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        _read_directory(candidate)
                    self.assertIs(
                        raised.exception.reason,
                        LocalInputFailureReason.DIRECTORY_UNREADABLE,
                    )

    def test_selected_symlink_directory_and_oversize_are_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for kind in ("symlink", "directory", "oversize"):
                with self.subTest(kind=kind):
                    directory = root / kind
                    directory.mkdir()
                    candidate = directory / "only.toml"
                    if kind == "symlink":
                        target = directory / "target"
                        target.write_bytes(b"target")
                        candidate.symlink_to(target)
                    elif kind == "directory":
                        candidate.mkdir()
                    else:
                        candidate.write_bytes(b"large")
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        _read_directory(directory, maximum_file_bytes=4)
                    self.assertIs(
                        raised.exception.reason,
                        LocalInputFailureReason.INVALID_SELECTED_FILE,
                    )

    def test_directory_replacement_cannot_redirect_selected_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "inputs"
            directory.mkdir()
            (directory / "only.toml").write_bytes(b"opened")
            replacement = Path(temporary) / "replacement"
            replacement.mkdir()
            (replacement / "only.toml").write_bytes(b"replacement")
            original_scandir = os.scandir

            def replace_directory(descriptor: int):
                directory.rename(directory.with_name("opened"))
                replacement.rename(directory)
                return original_scandir(descriptor)

            with patch("magnet_provider.local_input.os.scandir", replace_directory):
                snapshot = _read_directory(directory)

        self.assertEqual(snapshot, (b"opened",))

    def test_selected_fifo_uses_exact_nonblocking_dir_fd_open(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "inputs"
            directory.mkdir()
            (directory / "only.toml").write_bytes(b"placeholder")
            fifo = Path(temporary) / "fifo"
            os.mkfifo(fifo)
            fifo_descriptor = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
            selected_call: list[tuple[object, ...]] = []
            original_open = os.open

            def open_input(path: object, flags: int, *, dir_fd: int | None = None) -> int:
                if dir_fd is not None:
                    selected_call.append((path, flags, dir_fd))
                    return fifo_descriptor
                return original_open(path, flags)

            with patch("magnet_provider.local_input.os.open", open_input):
                with self.assertRaises(LocalInputSnapshotError) as raised:
                    _read_directory(directory)

        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        self.assertEqual(selected_call[0][:2], ("only.toml", flags))
        self.assertIsInstance(selected_call[0][2], int)
        self.assertIs(raised.exception.reason, LocalInputFailureReason.INVALID_SELECTED_FILE)
        with self.assertRaises(OSError):
            os.fstat(selected_call[0][2])

    def test_unexpected_directory_validation_failure_closes_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            descriptors: list[int] = []
            original_open = os.open

            def capture_open(*args: object, **kwargs: object) -> int:
                descriptor = original_open(*args, **kwargs)
                descriptors.append(descriptor)
                return descriptor

            with patch("magnet_provider.local_input.os.open", capture_open), patch(
                "magnet_provider.local_input._require_directory_descriptor",
                side_effect=RuntimeError("sentinel"),
            ):
                with self.assertRaisesRegex(RuntimeError, "sentinel"):
                    _read_directory(directory)

            with self.assertRaises(OSError):
                os.fstat(descriptors[0])

    def test_directory_close_failure_is_classified_or_preserves_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "one.toml").write_bytes(b"one")
            (directory / "two.toml").write_bytes(b"two")
            original_close = os.close

            def close_then_fail(descriptor: int) -> None:
                original_close(descriptor)
                raise OSError

            for maximum_entries, reason in (
                (8, LocalInputFailureReason.DIRECTORY_UNREADABLE),
                (1, LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES),
            ):
                with self.subTest(reason=reason.value), patch(
                    "magnet_provider.local_input.os.close",
                    close_then_fail,
                ):
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        _read_directory(directory, maximum_entries=maximum_entries)
                    self.assertIs(raised.exception.reason, reason)

    def test_scandir_close_failure_is_classified_or_preserves_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "one.toml").write_bytes(b"one")
            (directory / "two.toml").write_bytes(b"two")
            original_scandir = os.scandir

            def open_failing_scandir(descriptor: int) -> _CloseFailingScandir:
                return _CloseFailingScandir(original_scandir(descriptor))

            for maximum_entries, reason in (
                (8, LocalInputFailureReason.DIRECTORY_UNREADABLE),
                (1, LocalInputFailureReason.TOO_MANY_DIRECTORY_ENTRIES),
            ):
                with self.subTest(reason=reason.value), patch(
                    "magnet_provider.local_input.os.scandir",
                    open_failing_scandir,
                ):
                    with self.assertRaises(LocalInputSnapshotError) as raised:
                        _read_directory(directory, maximum_entries=maximum_entries)
                    self.assertIs(raised.exception.reason, reason)

    def test_scandir_iteration_failure_is_path_free_and_closed(self) -> None:
        self._assert_scandir_iteration_failure(close_error=None)

    def test_scandir_iteration_failure_survives_close_failure(self) -> None:
        self._assert_scandir_iteration_failure(
            close_error=OSError("private close path")
        )

    def _assert_scandir_iteration_failure(
        self,
        *,
        close_error: OSError | None,
    ) -> None:
        entries = _IterationFailingScandir(close_error)
        with tempfile.TemporaryDirectory() as temporary, patch(
            "magnet_provider.local_input.os.scandir", return_value=entries
        ):
            with self.assertRaises(LocalInputSnapshotError) as raised:
                _read_directory(Path(temporary))
        self.assertIs(
            raised.exception.reason,
            LocalInputFailureReason.DIRECTORY_UNREADABLE,
        )
        self.assertNotIn("private", repr(raised.exception))
        self.assertTrue(entries.close_attempted)


def _read_directory(
    directory: Path,
    *,
    maximum_entries: int = 8,
    maximum_files: int = 4,
    maximum_file_bytes: int = 16,
) -> tuple[bytes, ...]:
    return read_ordered_bounded_regular_files(
        directory,
        filename_suffix=".toml",
        maximum_directory_entries=maximum_entries,
        maximum_files=maximum_files,
        maximum_file_bytes=maximum_file_bytes,
    )


class _FailingSource:
    def __init__(
        self,
        *,
        read_error: BaseException | None = None,
        close_error: OSError | None = None,
    ) -> None:
        self.closed = False
        self._read_error = OSError() if read_error is None else read_error
        self._close_error = close_error
        self._descriptor: int | None = None

    def attach(self, descriptor: int, _mode: str) -> _FailingSource:
        self._descriptor = descriptor
        return self

    def read(self, _maximum_bytes: int) -> bytes:
        raise self._read_error

    def close(self) -> None:
        if self._descriptor is None:
            raise AssertionError("source was not attached")
        os.close(self._descriptor)
        self.closed = True
        if self._close_error is not None:
            raise self._close_error


class _CloseFailingSource(_FailingSource):
    def read(self, _maximum_bytes: int) -> bytes:
        return b"input"


class _CloseFailingScandir:
    def __init__(self, entries: object) -> None:
        self._entries = entries

    def __iter__(self):
        return iter(self._entries)  # type: ignore[arg-type]

    def close(self) -> None:
        self._entries.close()  # type: ignore[attr-defined]
        raise OSError


class _IterationFailingScandir:
    def __init__(self, close_error: OSError | None) -> None:
        self._close_error = close_error
        self.close_attempted = False

    def __iter__(self) -> _IterationFailingScandir:
        return self

    def __next__(self) -> os.DirEntry[str]:
        raise OSError("private iteration path")

    def close(self) -> None:
        self.close_attempted = True
        if self._close_error is not None:
            raise self._close_error


if __name__ == "__main__":
    unittest.main()
