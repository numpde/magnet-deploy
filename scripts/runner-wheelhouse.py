"""Capture supplied wheel bytes, not package policy, for a G01 image build.

The caller owns a private capture envelope and removes it on every outcome.
Sources have one trusted operator writer; this is not a hostile-filesystem race
boundary. Locks and uv, not this transport manifest, authorize installation.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


MAX_FILES = 128
MAX_FILE_BYTES = 2 * 1024**3
MAX_TOTAL_BYTES = 16 * 1024**3
CHUNK_BYTES = 1024**2
_WHEEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,239}\.whl", re.ASCII)


class CaptureRejected(ValueError):
    """Carry only authored, path-free reasons to the operator renderer."""


def _filesystem_failure(operation: str, error: OSError) -> CaptureRejected:
    """Expose the failed phase and safe errno meaning, never a private path."""
    reason = {
        errno.EACCES: "access was denied",
        errno.EPERM: "access was denied",
        errno.ENOSPC: "storage is exhausted",
        errno.EDQUOT: "the storage quota is exhausted",
        errno.ENOENT: "an input disappeared or is absent",
        errno.EEXIST: "the capture destination already exists",
        errno.ELOOP: "an input became a symbolic link",
    }.get(error.errno, "the filesystem operation did not succeed")
    return CaptureRejected(f"{operation}: {reason}")


def _controlled_directory(value: str) -> Path:
    """Require an existing canonical absolute directory controlled by this UID."""
    if not value or len(value) > 4096 or not value.startswith("/"):
        raise CaptureRejected("use a canonical absolute directory path")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise CaptureRejected("directory paths must not contain control characters")
    path = Path(value)
    try:
        if os.path.realpath(value, strict=True) != value:
            raise CaptureRejected("directory paths must not contain aliases or symbolic links")
        facts = path.lstat()
    except OSError as error:
        raise _filesystem_failure("inspecting a directory", error) from None
    if not stat.S_ISDIR(facts.st_mode):
        raise CaptureRejected("the selected input must be a directory")
    if facts.st_uid != os.getuid() or facts.st_mode & 0o022:
        raise CaptureRejected("directories must be operator-owned and deny non-owner writes")
    return path


def _wheel_names(source: Path) -> list[str]:
    """Admit a bounded flat directory; unexpected entries are never skipped."""
    names: list[str] = []
    try:
        with os.scandir(source) as entries:
            for entry in entries:
                if len(names) == MAX_FILES:
                    raise CaptureRejected(f"a wheelhouse may contain at most {MAX_FILES} files")
                if _WHEEL_NAME.fullmatch(entry.name) is None:
                    raise CaptureRejected("the wheelhouse must contain only plain ASCII .whl filenames")
                if not entry.is_file(follow_symlinks=False):
                    raise CaptureRejected("wheelhouse entries must be regular files, not links or directories")
                names.append(entry.name)
    except OSError as error:
        raise _filesystem_failure("enumerating the wheelhouse", error) from None
    return sorted(names)


def _copy_wheel(source: Path, destination: Path, total: int) -> dict[str, str | int]:
    """Stream one file into fresh storage and hash the bytes actually copied."""
    operation = "opening a wheel"
    try:
        descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as original:
            facts = os.fstat(original.fileno())
            if not stat.S_ISREG(facts.st_mode):
                raise CaptureRejected("an opened wheel must be a regular file")
            if facts.st_uid != os.getuid() or facts.st_mode & 0o022:
                raise CaptureRejected("wheels must be operator-owned and deny non-owner writes")
            if not 0 < facts.st_size <= MAX_FILE_BYTES:
                raise CaptureRejected(f"each wheel must contain 1 to {MAX_FILE_BYTES} bytes")
            if total + facts.st_size > MAX_TOTAL_BYTES:
                raise CaptureRejected(f"wheel bytes must total at most {MAX_TOTAL_BYTES} bytes")
            digest = hashlib.sha256()
            size = 0
            operation = "creating a captured wheel"
            with destination.open("xb") as captured:
                while True:
                    operation = "reading a wheel"
                    chunk = original.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
                        raise CaptureRejected("wheel growth exceeded the capture byte limit")
                    operation = "writing a captured wheel"
                    captured.write(chunk)
                    digest.update(chunk)
                if size != facts.st_size or os.fstat(original.fileno()).st_size != facts.st_size:
                    raise CaptureRejected("a wheel changed size during capture; repeat with a stable wheelhouse")
            operation = "finalizing a captured wheel"
            destination.chmod(0o444)
    except OSError as error:
        raise _filesystem_failure(operation, error) from None
    return {"filename": source.name, "size": size, "sha256": digest.hexdigest()}


def capture(source: str, envelope: str) -> str:
    """Return the completed snapshot digest, leaving partial state to the caller.

An empty source deliberately supplies no wheels. The canonical manifest is
sorted-key, compact ASCII JSON with filename-sorted records and one final LF;
its digest includes that LF. It lives outside both Docker build contexts.
"""
    root = _controlled_directory(envelope)
    selected = _controlled_directory(source) if source else None
    names = _wheel_names(selected) if selected is not None else []
    destination = root / "wheelhouse"
    manifest_path = root / "wheelhouse-manifest"
    try:
        if manifest_path.exists() or manifest_path.is_symlink():
            raise CaptureRejected("the capture manifest destination must be unused")
        destination.mkdir(mode=0o700)
    except OSError as error:
        raise _filesystem_failure("preparing the capture", error) from None
    records = []
    total = 0
    for name in names:
        record = _copy_wheel(selected / name, destination / name, total)
        records.append(record)
        total += record["size"]
    manifest = (
        json.dumps(
            {"format": "magnet.runner.wheelhouse.v1", "files": records},
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ) + "\n"
    ).encode("ascii")
    try:
        with manifest_path.open("xb") as output:
            output.write(manifest)
        manifest_path.chmod(0o444)
    except OSError as error:
        raise _filesystem_failure("finalizing the transport manifest", error) from None
    return "sha256:" + hashlib.sha256(manifest).hexdigest()


def main() -> int:
    """Render authored capture failures without private paths or tracebacks."""
    if len(sys.argv) != 3:
        print("Cannot capture runner wheels: provide a source directory (or empty source) and a private capture envelope.", file=sys.stderr)
        return 2
    try:
        result = capture(sys.argv[1], sys.argv[2])
    except CaptureRejected as error:
        print(f"Cannot capture runner wheels: {error}.", file=sys.stderr)
        return 2
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
