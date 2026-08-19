import argparse
import contextlib
import datetime
import functools
import hashlib
import inspect
import itertools
import json
import lzma
import os
import pathlib
import pickle
import subprocess
import sys
import threading
import time
import traceback
import typing
from functools import wraps
from pathlib import Path

from magnet.twig2 import get_logger
from .files import mkdir, relpath

T = typing.TypeVar("T")

log = get_logger("magnet")

_HASH_SELECT_KEY_CALLSITES: dict[str, str] = { }
_HASH_SELECT_WARNED_KEYS: set[str] = set()
_HASH_SELECT_KEY_CALLSITES_LOCK = threading.Lock()


def utcnow(to_str=True):
    now = datetime.datetime.now(tz=None)

    if to_str:
        return now.strftime("%Y%m%d_%H%M%S")
    else:
        return now


def unlist1(iterable: typing.Iterable[T]) -> T:
    """
    Return the single element from an iterable.

    The iterable must contain exactly one element.
    Raises ValueError if the iterable is empty or has more than one element.
    """
    iterator = iter(iterable)

    try:
        first = next(iterator)
    except StopIteration:
        raise ValueError("Expected iterable with exactly one element, got empty iterable") from None

    try:
        second = next(iterator)
    except StopIteration:
        return first

    raise ValueError(
        f"Expected iterable with exactly one element, got at least two: {first!r}, {second!r}, ...",
    )


def at_most_n(iterable: typing.Iterable[T], n: int) -> typing.Iterator[T]:
    """
    Yield at most n elements from an iterable.
    """

    for (_, x) in zip(range(n), iterable):
        yield x


def disk_memoize(func):
    """
    Decorator: caches function output to disk based on arguments hash.
    If a cache file already exists, loads it (supports .xz or .zst).
    Otherwise, writes to .zst (Zstandard) using multithreaded compression.
    """

    import zstandard as zstd

    caller_file = Path(inspect.currentframe().f_back.f_code.co_filename).resolve()
    cache_dir = mkdir(caller_file.parent / ".cache")

    @wraps(func)
    def wrapper(*args, **kwargs):
        # Create cache key
        h = hashlib.sha256()
        h.update(pickle.dumps((args, kwargs), protocol=pickle.HIGHEST_PROTOCOL))
        hex_digest = h.hexdigest()[:16]

        base = cache_dir / f"{func.__name__}_{hex_digest}"
        zst_file = base.with_suffix(".zst")
        xz_file = base.with_suffix(".xz")

        if zst_file.exists():
            log.info(f"Loading cached result for {func.__name__} from {relpath(zst_file)}")
            with open(zst_file, "rb") as f:
                dctx = zstd.ZstdDecompressor()
                with dctx.stream_reader(f) as reader:
                    return pickle.load(reader)

        elif xz_file.exists():
            log.info(f"Loading cached result for {func.__name__} from {relpath(xz_file)}")
            with lzma.open(xz_file, "rb") as f:
                return pickle.load(f)

        # Compute result and store as .zst
        result = func(*args, **kwargs)

        cctx = zstd.ZstdCompressor(level=10, threads=-1)
        with open(zst_file, "wb") as f:
            with cctx.stream_writer(f) as writer:
                pickle.dump(result, writer, protocol=pickle.HIGHEST_PROTOCOL)

        log.info(f"Cached result for {func.__name__} to {relpath(zst_file)}")
        return result

    return wrapper


def str2bool(v) -> bool:
    match str(v).strip().lower():
        case "yes" | "true" | "t" | "1" | "on":
            return True
        case "no" | "false" | "f" | "0" | "off":
            return False
        case _:
            raise argparse.ArgumentTypeError("Boolean-like value expected.")


def in_screen_or_tmux() -> bool:
    return "STY" in os.environ or "TMUX" in os.environ


def r(x: float, digits: int = 3) -> float:
    import math
    from sigfig import round as sround

    if digits < 1:
        raise ValueError("digits must be >= 1")

    if not math.isfinite(x):
        return x

    if x == 0.0:
        return 0.0

    y = float(sround(x, sigfigs=digits, warn=False))

    return 0.0 if y == 0.0 else y


class PathEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, pathlib.Path):
            return str(obj)

        return super().default(obj)


def get_git_commit_hash():
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"]).decode().strip()
    except Exception as ex:
        log.warning(f"Couldn't get the git commit hash: {ex}")
        return "unknown"


def stable_hash_digest(item: typing.Any, *, key: typing.Optional[typing.Any] = None) -> bytes:
    """
    Stable SHA-256 digest for deterministic split/sampling decisions.

    The payload convention is intentionally shared across dataset helpers:
    hash `str(item)` when `key is None`, otherwise hash `str(item)::str(key)`.
    """

    payload = str(item) if key is None else f"{str(item)}::{str(key)}"
    return hashlib.sha256(payload.encode("utf-8")).digest()


def stable_hash_fraction(item: typing.Any, *, key: typing.Optional[typing.Any] = None) -> float:
    """
    Stable hash coordinate in `[0, 1)`.
    """

    digest = stable_hash_digest(item, key=key)
    return int.from_bytes(digest, byteorder="big") / (1 << (8 * len(digest)))


def hash_select(item: typing.Any, frac: float | None, key: typing.Optional[typing.Any] = None) -> bool | float:
    """
    Deterministically returns True with probability ``frac`` based on the SHA-256
    hash of *item* and an optional *key* (or seed/nonce).

    Parameters
    ----------
    item : Any
        The value to hash (converted to str).
    frac : float
        Desired probability of returning True. Must be in [0, 1].
    key : Any, optional
        A seed or key to vary the deterministic output. If None, only *item* is used.

    Returns
    -------
    bool | float
        True if the hashed value is below *frac*, else False. If `frac=None`,
        return the raw stable hash coordinate in `[0, 1)`.

    Notes
    -----
    - Same (item, key) pair always yields the same output.
    - Different keys shift the hash space partitioning.
    - Reusing a non-null key from multiple source lines emits a warning because
      it can couple independent deterministic sampling decisions.
    """
    if frac is not None:
        if not 0.0 <= frac <= 1.0:
            raise ValueError("frac must be between 0 and 1 (inclusive)")

    if (frac == 0.0) or (frac == 1.0):
        return bool(frac)

    if key is not None:
        key_str = str(key)
        caller = sys._getframe(1)
        callsite = f"{relpath(caller.f_code.co_filename)}:{caller.f_lineno}"

        with _HASH_SELECT_KEY_CALLSITES_LOCK:
            first_callsite = _HASH_SELECT_KEY_CALLSITES.setdefault(key_str, callsite)

            if (first_callsite != callsite) and (key_str not in _HASH_SELECT_WARNED_KEYS):
                _HASH_SELECT_WARNED_KEYS.add(key_str)
                log.warning(f"hash_select key {key_str!r} used at {first_callsite} and {callsite}")

    h = stable_hash_fraction(item, key=key)

    if frac is None:
        return h
    else:
        return h < frac


def hashed(obj: object) -> str:
    from omegaconf import OmegaConf, DictConfig, ListConfig

    # 1. Resolve OmegaConf objects to standard Python types (dict/list)
    if isinstance(obj, (DictConfig, ListConfig)):
        obj = OmegaConf.to_container(obj, resolve=True)

    # 2. Serialize to JSON with SORTED keys (Canonical representation)
    # default=str handles edge cases like Path() objects
    s = json.dumps(obj, sort_keys=True, default=str)

    return hashlib.sha256(s.encode()).hexdigest()


def maybe_none(type_: typing.Type[T]) -> typing.Callable[[str], typing.Optional[T]]:
    """
    Utility to allow 'None' in the CLI argument.
    """

    def parser(s: str) -> typing.Optional[T]:
        match s.lower().strip('"').strip("'"):
            case "none" | "null" | "nil":
                return None
            case _:
                return type_(s)

    return parser


def true_every(n: int, *, on: str = "end") -> typing.Iterator[bool]:
    """
    Yields an infinite stream with exactly one True every n items.

    `on`:
      - "end":  ... False, False, True  (True at positions n, 2n, 3n, ...)
      - "start": True, False, False ... (True at positions 1, n+1, 2n+1, ...)
    """
    if n <= 0:
        raise ValueError("n must be >= 1")

    if on not in { "start", "end" }:
        raise ValueError("true_on must be 'start' or 'end'")

    start = 1 if on == "end" else 0

    for i in itertools.count(start):
        yield (i % n) == 0


@contextlib.contextmanager
def on_error(printer=None):
    """
    Context manager that catches exceptions, logs a warning, and suppresses them.
    """
    try:
        yield
    except Exception as ex:
        if printer is not None:
            printer(f"Suppressed exception: {ex}")


def countdown(interval_s: float) -> typing.Iterator[float]:
    deadline = time.monotonic() + float(interval_s)

    while 0 <= (remaining := (deadline - time.monotonic())):
        yield float(remaining)


def once(
        log_func,
        logged_locations=set(),  # intentional shared state
        logged_locations_lock=threading.Lock(),  # shared lock per instance
):
    @functools.wraps(log_func)
    def wrapper(message):
        frame = inspect.currentframe().f_back
        location = (frame.f_code.co_filename, frame.f_lineno)

        with logged_locations_lock:
            if location in logged_locations:
                return

            logged_locations.add(location)

        log_func(message)

    return wrapper


class Timer:
    def __init__(self):
        self.start: float | None = None
        self.stop: float | None = None

    def __enter__(self):
        self.start = time.perf_counter()
        self.stop = None
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.stop = time.perf_counter()

    @property
    def elapsed(self):
        assert self.start
        return (self.stop if self.stop else time.perf_counter()) - self.start


class IterTimer:
    """
    Iterator that resets its internal clock on every `next()` call.
    Useful for measuring the duration of a loop iteration from the top.
    """
    __slots__ = ('_start',)

    def __init__(self):
        self._start = time.perf_counter()

    def __iter__(self):
        return self

    def __next__(self):
        # Reset timer at the start of the iteration
        self._start = time.perf_counter()
        return self

    def dt(self) -> float:
        """Time elapsed since the loop iteration started (since __next__ called)."""
        return time.perf_counter() - self._start


def is_positive_int(x: object) -> bool:
    """Return True only for plain Python ints ≥ 1; bool is intentionally excluded."""

    return type(x) is int and x >= 1


class Require:
    """
    Boolean guard that is meant to be *consumed* via `|`.

    Patterns:

        Require(cond) | "message"
        Require(cond) | ValueError("message")
        Require(cond) | ValueError

    You can also chain multiple Requires and only raise at the end:

        Require(a) | Require(b) | TypeError("...")

    Notes:
    - Python evaluates operands eagerly, so the right-hand `Require(...)` is still constructed.
      To avoid "unused" warnings in such chains, `Require | Require` marks both as used.
    - `__del__` is best-effort; if you need strictness, prefer explicit raising.
    """

    __slots__ = ("ok", "_used", "_tb")

    warn_unused: bool = True  # set False to disable globally

    def __init__(self, ok: bool):
        self.ok = bool(ok)
        self._used = False
        self._tb = None if self.ok else "".join(traceback.format_stack(limit=12))

    def __bool__(self) -> bool:
        return self.ok

    def __or__(self, rhs: object) -> "Require":
        # Any use of `|` counts as "consumed".
        self._used = True

        # Support: Require(...) | Require(...)
        if isinstance(rhs, Require):
            rhs._used = True  # suppress rhs unused warning in chains
            if self.ok or rhs.ok:
                return Require(True)

            out = Require(False)
            # keep earliest creation site for debugging
            out._tb = self._tb or rhs._tb
            return out

        # Support: Require(ok) | error_spec  (str | Exception | Type[Exception])
        if self.ok:
            return self

        if isinstance(rhs, str):
            raise ValueError(rhs)
        if isinstance(rhs, type) and issubclass(rhs, Exception):
            raise rhs()
        if isinstance(rhs, Exception):
            raise rhs

        raise TypeError(f"expected Require | str | Exception | Type[Exception], got {type(rhs)!r}")

    def __del__(self) -> None:
        # Note: getattr defaults to True to handle partially initialized objects
        # (crashed in __init__). We suppress the warning so the real error surfaces.
        if (
                self.warn_unused
                and not getattr(self, 'ok', True)
                and not getattr(self, '_used', True)
        ):
            msg = (
                    "Require(False) was never `|`-ed.\n"
                    "Created at:\n" + (self._tb or "")
            )

            try:
                log.warning(msg, RuntimeWarning, stacklevel=2)
            except Exception:
                # best-effort: __del__ must not raise
                try:
                    log.warning(msg)
                except Exception:
                    pass


def verbose_call_counter(f):
    count = 0

    def wrapped(*args, **kwargs):
        nonlocal count
        count += 1
        log.info(f"{f.__name__} call count: {count}")
        return f(*args, **kwargs)

    return wrapped


class Watchdog:
    def __init__(self, timeout_s: float, on_stall: typing.Callable[[str], None]):
        self.timeout_s = timeout_s
        self.on_stall = on_stall
        self._last_seen: dict[str, float] = { }

    def register(self, workers: typing.Iterable[str]):
        now = time.monotonic()
        for w in workers:
            self._last_seen[w] = now

    def heartbeat(self, worker_id: str):
        self._last_seen[worker_id] = time.monotonic()

    def check(self):
        now = time.monotonic()
        # List conversion required because on_stall might modify the dict implicitly
        # (though ideally it shouldn't, defensive coding)
        for w, last_t in list(self._last_seen.items()):
            if (now - last_t) > self.timeout_s:
                self.on_stall(w)
                self._last_seen[w] = now  # Reset timer immediately to avoid loop-triggering
