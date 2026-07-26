"""Prove bounded local-file snapshots are mechanical and path-free."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from magnet_provider.local_input import (
    LocalInputFailureReason,
    LocalInputSnapshotError,
    read_bounded_regular_file,
)


class LocalInputSnapshotTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
