"""Live zstd frame stack with compacted sealed frames.

`ZstdFrameStackWriter` appends arbitrary byte chunks to one `.zst` file as a
block-flushed live frame. The same bytes are kept in memory so the live tail can
be replaced by a compact sealed frame without decoding it from disk.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, BinaryIO

import zstandard as zstd

Pathish = str | Path
BytesLike = bytes | bytearray | memoryview

_LIVE_COMPRESSION_LEVEL = 1
_COMPACT_COMPRESSION_LEVEL = 19
_COPY_CHUNK_SIZE = 1 << 20


class ZstdFrameStackWriter:
    """Append block-flushed bytes, then compact the accumulated live frame.

    Share one writer across producer threads. Multiple writer instances pointed
    at the same path do not share live-tail offsets or in-memory compaction data.
    The process that constructs the writer owns it; forked children must report
    through the owner instead of touching inherited compressor state.
    """

    def __init__(self, path: Pathish) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

        self._live_frame_offset = self.path.stat().st_size if self.path.exists() else 0
        self._live_raw = bytearray()
        self._file: BinaryIO | None = None
        self._writer: Any | None = None
        self._closed = False
        self._lock = threading.RLock()
        self._pid = os.getpid()

    def __enter__(self) -> "ZstdFrameStackWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def write(self, data: BytesLike) -> int:
        """Append `data` to the live frame and make it stream-readable."""
        with self._lock:
            self._check_owner_process()

            if self._closed:
                raise RuntimeError("closed")

            if (n_bytes := len(data)) == 0:
                return 0

            self._open_live_frame()
            assert self._writer is not None
            assert self._file is not None

            self._writer.write(data)
            self._writer.flush(zstd.FLUSH_BLOCK)
            self._file.flush()
            self._live_raw.extend(data)

            return n_bytes

    def compact(self) -> None:
        """Replace the current live tail with one compact sealed frame."""
        with self._lock:
            self._check_owner_process()

            if self._closed:
                raise RuntimeError("closed")

            if not self._live_raw:
                return

            self._close_live_frame()
            compact_frame = zstd.ZstdCompressor(level=_COMPACT_COMPRESSION_LEVEL).compress(bytes(self._live_raw))

            tmp = self.path.with_name(f".{self.path.name}.compact.tmp.{os.getpid()}")
            try:
                with self.path.open("rb") as src, tmp.open("wb") as dst:
                    self._copy_prefix(src, dst, n_bytes=self._live_frame_offset)
                    dst.write(compact_frame)
                    dst.flush()
                    os.fsync(dst.fileno())

                os.replace(tmp, self.path)
            finally:
                if tmp.exists():
                    tmp.unlink()

            self._live_raw.clear()
            self._live_frame_offset = self.path.stat().st_size

    def close(self) -> None:
        """Compact the live tail and close the writer."""
        with self._lock:
            self._check_owner_process()

            if self._closed:
                return

            if self._live_raw:
                self.compact()
            else:
                self._close_live_frame()

            self._closed = True

    def _check_owner_process(self) -> None:
        if os.getpid() != self._pid:
            raise RuntimeError("writer used from non-owner process")

    def _open_live_frame(self) -> None:
        if self._writer is not None:
            return

        self._file = self.path.open("ab", buffering=0)
        compressor = zstd.ZstdCompressor(level=_LIVE_COMPRESSION_LEVEL)
        self._writer = compressor.stream_writer(self._file, closefd=False)

    def _close_live_frame(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None

        if self._file is not None:
            self._file.flush()
            self._file.close()
            self._file = None

    @staticmethod
    def _copy_prefix(src: BinaryIO, dst: BinaryIO, *, n_bytes: int) -> None:
        remaining = int(n_bytes)

        while remaining > 0:
            chunk = src.read(min(_COPY_CHUNK_SIZE, remaining))
            assert chunk
            dst.write(chunk)
            remaining -= len(chunk)
