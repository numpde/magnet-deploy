"""Snapshot bounded local files without interpreting their contents."""

from __future__ import annotations

from enum import Enum
import os
from pathlib import Path
import stat
from typing import BinaryIO, Callable


class LocalInputFailureReason(Enum):
    UNREADABLE = "unreadable"
    NOT_REGULAR = "not_regular"
    TOO_LARGE = "too_large"


class LocalInputSnapshotError(ValueError):
    """Report a path-free mechanical failure to snapshot local input."""

    __slots__ = ("reason",)

    def __init__(self, reason: LocalInputFailureReason) -> None:
        if type(reason) is not LocalInputFailureReason:
            raise TypeError("reason must be an exact LocalInputFailureReason")
        self.reason = reason
        super().__init__("local input snapshot failed")


def read_bounded_regular_file(
    path: Path,
    /,
    *,
    maximum_bytes: int,
) -> bytes:
    """Read one leaf without following it or blocking on a special file."""

    _require_request(path, maximum_bytes)
    raw = _read_open_file(_open_file(path), maximum_bytes)
    if len(raw) > maximum_bytes:
        raise LocalInputSnapshotError(LocalInputFailureReason.TOO_LARGE)
    return raw


def _require_request(path: object, maximum_bytes: object) -> None:
    if not isinstance(path, Path):
        raise TypeError("path must be a Path")
    if type(maximum_bytes) is not int:
        raise TypeError("maximum_bytes must be an exact int")
    if maximum_bytes <= 0:
        raise ValueError("maximum_bytes must be positive")


def _read_open_file(descriptor: int, maximum_bytes: int) -> bytes:
    source = _open_regular_source(descriptor)
    read_succeeded = False
    try:
        raw = source.read(maximum_bytes + 1)
    except OSError:
        raise LocalInputSnapshotError(LocalInputFailureReason.UNREADABLE) from None
    else:
        read_succeeded = True
    finally:
        _close_owned(source.close, preserve_failure=not read_succeeded)
    return raw


def _open_regular_source(descriptor: int) -> BinaryIO:
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise LocalInputSnapshotError(LocalInputFailureReason.NOT_REGULAR)
        source = os.fdopen(descriptor, "rb")
        descriptor = -1
        return source
    except LocalInputSnapshotError:
        raise
    except OSError:
        raise LocalInputSnapshotError(LocalInputFailureReason.UNREADABLE) from None
    finally:
        if descriptor >= 0:
            _close_owned(lambda: os.close(descriptor), preserve_failure=True)


def _close_owned(
    close: Callable[[], object],
    *,
    preserve_failure: bool,
) -> None:
    try:
        close()
    except OSError:
        if not preserve_failure:
            raise LocalInputSnapshotError(LocalInputFailureReason.UNREADABLE) from None


def _open_file(path: Path) -> int:
    try:
        return os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except OSError:
        raise LocalInputSnapshotError(LocalInputFailureReason.UNREADABLE) from None
