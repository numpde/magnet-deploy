"""Lightweight opt-in process-local timing counters."""

from __future__ import annotations

import atexit
import os
import time
from collections import defaultdict
from contextlib import contextmanager
from multiprocessing import current_process
from typing import Iterator

from magnet import log
from magnet.utils.misc import str2bool

_TIMES_S: dict[str, float] = defaultdict(float)
_COUNTS: dict[str, int] = defaultdict(int)
_ATEXIT_REGISTERED = False
ENV_VAR = "MAGNET_TIMING"


def enabled() -> bool:
    """Return whether MAGNET_TIMING requests process-local timing logs."""

    return str2bool(os.environ.get(ENV_VAR, "0"))


def _ensure_atexit() -> None:
    global _ATEXIT_REGISTERED

    if _ATEXIT_REGISTERED:
        return

    atexit.register(report, "process exit")
    _ATEXIT_REGISTERED = True


@contextmanager
def timed(key: str) -> Iterator[None]:
    """Accumulate elapsed seconds and call counts under a named timing key."""

    if not enabled():
        yield
        return

    _ensure_atexit()

    started_at = time.perf_counter()

    try:
        yield
    finally:
        _TIMES_S[key] += time.perf_counter() - started_at
        _COUNTS[key] += 1


def count(key: str, n: int = 1) -> None:
    """Accumulate an event count without measuring elapsed time."""

    if not enabled():
        return

    _ensure_atexit()
    _COUNTS[key] += int(n)


def snapshot() -> list[dict[str, float | int | str | None]]:
    """Return structured process-local timing counters for audit artifacts."""

    rows = []

    for key in sorted(set(_TIMES_S) | set(_COUNTS)):
        seconds = _TIMES_S.get(key)
        count_ = _COUNTS.get(key, 0)
        rows.append(
            {
                "key": key,
                "seconds": seconds,
                "count": count_,
                "avg_ms": (1000.0 * seconds / count_ if seconds is not None and count_ else None),
            },
        )

    return rows


def report(context: str, reporter=log.debug) -> None:
    """Emit one compact timing line for the current process."""

    if not enabled() or (not _TIMES_S and not _COUNTS):
        return

    process = current_process()
    parts = []

    for key in sorted(_TIMES_S):
        elapsed_s = _TIMES_S[key]
        n = _COUNTS[key]
        if n > 0:
            parts.append(f"{key}={elapsed_s:.3f}s/{n} avg_ms={1000.0 * elapsed_s / n:.3f}")
        else:
            parts.append(f"{key}={elapsed_s:.3f}s")

    for key in sorted(set(_COUNTS).difference(_TIMES_S)):
        parts.append(f"{key}={_COUNTS[key]}")

    reporter(f"{context}: proc={process.name} " + " ".join(parts))
