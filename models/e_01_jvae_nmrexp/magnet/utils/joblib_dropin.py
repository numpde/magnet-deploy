"""
Tiny joblib-like Parallel built on concurrent.futures.

- Avoids hangs on SIGINT/SIGTERM and interpreter shutdown by explicitly
  unblocking the ProcessPoolExecutor manager thread and terminating &
  reaping workers.
- Library never hard-exits on SIGINT; it cleans up and propagates, letting
  the application decide how to exit.
- Installs a SIGINT cleanup handler at import time (main thread) so Ctrl+C
  cleans up pools even when they were created from background/daemon threads.
- Strengthens atexit/TERM cleanup; SIGTERM handler chains prior handler or
  exits if none.

Context
-------
Returning PyTorch tensors from forkserver/spawn workers can trigger
SCM_RIGHTS FD passing and cause teardown hangs. To avoid that without
changing call-sites, this module can pickle results in the worker so the
parent only receives bytes and unpickles — no FD passing.

API
---
@delayed
def fn(x): ...
Parallel(n_jobs=2, mp_context="forkserver")(
    (delayed(fn)(i) for i in range(10)),
    pickle_results=None,   # None=auto (forkserver & spawn), or bool
    progress=None,         # optional iterator wrapper (e.g., tqdm)
)
"""
from __future__ import annotations

import atexit
import multiprocessing as mp
import os
import pickle
import signal
import sys
import threading
import typing
import weakref
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

try:
    from magnet.twig import log
    _LOG_DEBUG = log.debug
except Exception:  # fallback if magnet.twig is unavailable
    def _LOG_DEBUG(msg: str) -> None:  # type: ignore[misc]
        pass

__all__ = ['delayed', 'Parallel']


# ----------------------------- task wrapper --------------------------------- #

class DelayedCall(typing.NamedTuple):
    fn: typing.Callable[..., typing.Any]
    args: tuple
    kwargs: dict

    def __call__(self) -> typing.Any:
        return self.fn(*self.args, **self.kwargs)


def delayed(fn: typing.Callable[..., typing.Any]) -> typing.Callable[..., DelayedCall]:
    """Factory producing pickle-safe callables for fn(*args, **kwargs)."""
    def wrapper(*args, **kwargs) -> DelayedCall:
        return DelayedCall(fn=fn, args=args, kwargs=kwargs)
    return wrapper


# --------------------------- invokers & init -------------------------------- #

def _invoke(task: typing.Callable[[], typing.Any]) -> typing.Any:
    return task()

def _invoke_then_pickle(task: typing.Callable[[], typing.Any]) -> bytes:
    return pickle.dumps(_invoke(task), protocol=pickle.HIGHEST_PROTOCOL)


def _validate_process_task_picklable(task: typing.Callable[[], typing.Any]) -> typing.Callable[[], typing.Any]:
    """
    Fail fast in the caller for process-mode submission errors.

    ProcessPoolExecutor otherwise surfaces non-pickleable tasks asynchronously from
    its QueueFeederThread, which can produce noisy background tracebacks even when the
    user-facing call already raised.
    """
    pickle.dumps(task, protocol=pickle.HIGHEST_PROTOCOL)
    return task


# ------------------------------ worker init --------------------------------- #

def _worker_init() -> None:
    # Parent handles KeyboardInterrupt; workers ignore SIGINT.
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except Exception:
        pass
    # Reduce PyTorch shared-memory FD passing issues (best-effort).
    try:
        import torch
        torch.multiprocessing.set_sharing_strategy('file_system')
    except Exception:
        pass


def _run(*fns):
    for fn in fns:
        if fn:
            fn()


# ------------------------------ cleanup hooks ------------------------------- #

_active_executors = weakref.WeakSet()
_active_thread_executors = weakref.WeakSet()
_cleaning_lock = threading.Lock()


def _close_call_queue(ex: ProcessPoolExecutor) -> None:
    """Best-effort: close call queue to break any blocking put()."""
    try:
        cq = getattr(ex, "_call_queue", None)
        if hasattr(cq, "close"):
            cq.close()
    except Exception:
        pass


def _kill_workers(ex: ProcessPoolExecutor) -> list:
    """
    Terminate workers; return a stable snapshot of Process objects
    for deterministic reaping.
    """
    snapshot: list = []
    try:
        processes = getattr(ex, "_processes", None)
        if isinstance(processes, dict):
            snapshot = list(processes.values())
            for p in snapshot:
                try:
                    if hasattr(p, "terminate"):
                        p.terminate()
                except Exception:
                    pass
    except Exception:
        pass
    return snapshot


def _reap_processes(procs, timeout_first: float = 1.0, timeout_kill: float = 0.5) -> None:
    """Join (and if needed kill+join) worker processes so no zombies linger."""
    for p in procs:
        try:
            p.join(timeout_first)
        except Exception:
            pass
    for p in procs:
        try:
            if getattr(p, "is_alive", lambda: False)():
                try:
                    p.kill()  # POSIX
                except Exception:
                    try:
                        p.terminate()
                    except Exception:
                        pass
                try:
                    p.join(timeout_kill)
                except Exception:
                    pass
        except Exception:
            pass


def _join_manager_thread(ex: ProcessPoolExecutor, timeout: float = 1.0) -> None:
    """Best-effort join of the private queue-management thread."""
    try:
        t = getattr(ex, "_queue_management_thread", None)
        if t is not None and getattr(t, "is_alive", lambda: False)():
            t.join(timeout=timeout)
    except Exception:
        pass


def _cleanup_executor(ex: ProcessPoolExecutor | None) -> None:
    """Idempotent, robust teardown of a single executor (no lingering children)."""
    if ex is None:
        return

    # 0) Unblock manager thread first.
    _close_call_queue(ex)

    # 1) Terminate workers and keep a stable snapshot for joins.
    procs = _kill_workers(ex)

    # 2) Tell manager thread to wind down.
    try:
        ex._shutdown_thread = True  # type: ignore[attr-defined]
    except Exception:
        pass

    # 3) Stop the executor without blocking on tasks.
    try:
        ex.shutdown(wait=False, cancel_futures=True)
    except Exception:
        try:
            ex.shutdown(wait=False)
        except Exception:
            pass

    # 4) Join manager thread briefly.
    _join_manager_thread(ex)

    # 5) Reap worker processes so mp.active_children() stabilizes.
    _reap_processes(procs, timeout_first=1.0, timeout_kill=0.5)

    # 6) Drop lingering process objects and unregister.
    try:
        if hasattr(ex, "_processes"):
            ex._processes.clear()
    except Exception:
        pass
    _active_executors.discard(ex)


def _cleanup_thread_executor(ex: ThreadPoolExecutor | None) -> None:
    """Best-effort teardown of a thread executor without waiting on running tasks."""
    if ex is None:
        return

    try:
        ex.shutdown(wait=False, cancel_futures=True)
    except Exception:
        try:
            ex.shutdown(wait=False)
        except Exception:
            pass

    _active_thread_executors.discard(ex)


def _cleanup_executors(*_args) -> None:
    """Teardown all active executors. Safe to call multiple times."""
    with _cleaning_lock:
        for ex in list(_active_executors):
            _cleanup_executor(ex)
        for ex in list(_active_thread_executors):
            _cleanup_thread_executor(ex)


# Register cleanup on interpreter exit.
atexit.register(_cleanup_executors)

# Register cleanup on SIGTERM; chain previous handler. If none, exit(143).
try:
    _prev_term = signal.getsignal(signal.SIGTERM)

    def _on_sigterm(signum, frame):
        _cleanup_executors(signum, frame)
        if callable(_prev_term) and _prev_term not in (signal.SIG_DFL, signal.SIG_IGN):
            try:
                _prev_term(signum, frame)
                return
            except SystemExit:
                raise
            except BaseException:
                # Fall through to hard-exit
                pass
        # Default/ignored: ensure process actually terminates after cleanup.
        try:
            os._exit(143)  # 128 + SIGTERM
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _on_sigterm)
except (ValueError, AttributeError):
    # Not in main thread or platform without SIGTERM.
    pass

# Install a SIGINT cleanup hook at import time from the main thread.
# This ensures Ctrl+C cleans up pools even if they were created in background threads.
try:
    if threading.current_thread() is threading.main_thread():
        _prev_int = signal.getsignal(signal.SIGINT)

        def _on_sigint(signum, frame):
            had_thread_executors = bool(list(_active_thread_executors))
            _cleanup_executors(signum, frame)

            # In multiprocessing child processes, active ThreadPoolExecutor workers are
            # non-daemon threads. After SIGINT they can keep the child alive even though
            # the main thread receives KeyboardInterrupt. In that situation, exit the
            # child promptly after cleanup so the parent process group can unwind.
            try:
                if had_thread_executors and (mp.parent_process() is not None):
                    os._exit(130)
            except Exception:
                pass

            if callable(_prev_int) and _prev_int not in (signal.SIG_DFL, signal.SIG_IGN):
                _prev_int(signum, frame)
        signal.signal(signal.SIGINT, _on_sigint)
except (ValueError, AttributeError):
    # Import happened off the main thread or SIGINT unsupported.
    pass


# ------------------------------ small utils --------------------------------- #

def _maybe_len(obj: typing.Any) -> str:
    try:
        return str(len(obj))
    except Exception:
        return "?"


# -------------------------------- Parallel ---------------------------------- #

class Parallel:
    """
    Minimal parallel map with optional worker-side pickling.

    Args
    ----
    n_jobs:
        -1 = all cores; 0 = local (no pool); else exact worker count.
    batch_size:
        Chunksize for executor.map (default 1).
    mp_context:
        "spawn" | "fork" | "forkserver" | "threading".
    verbose:
        If True, emit debug logs via magnet.twig.log (no-op fallback).
    initializer:
        Optional callable to run in each worker (or once for threading/local).

    Call
    ----
    __call__(tasks, progress=None, *, pickle_results=None)

    pickle_results:
        None → auto: use for 'forkserver' and 'spawn'.
        True → workers return bytes; parent unpickles (avoids SCM_RIGHTS).
        False → return results directly (fastest; unsafe for tensors on
                 forkserver/spawn).
    """

    def __init__(
        self,
        n_jobs: int = -1,
        batch_size: int | None = 1,
        mp_context: typing.Literal['spawn', 'fork', 'forkserver', 'threading'] = 'spawn',
        verbose: bool = False,
        initializer: typing.Callable[[], None] | None = None,
    ):
        self.n_jobs = (mp.cpu_count() if n_jobs == -1 else int(n_jobs))
        self.batch_size = int(batch_size or 1)
        self.mp_context = mp_context
        self.verbose = verbose
        self.initializer = initializer

    def __call__(
        self,
        tasks: typing.Iterable[typing.Callable[[], typing.Any]],
        progress: typing.Callable[[typing.Iterable], typing.Iterable] | None = None,
        *,
        pickle_results: bool | None = None,
    ) -> list:
        # Decide pickling policy.
        if pickle_results is None:
            do_pickle = (self.mp_context in ('forkserver', 'spawn'))
        else:
            do_pickle = bool(pickle_results)

        if self.verbose:
            _LOG_DEBUG(
                f'Parallel(start): ctx={self.mp_context} '
                f'n_jobs={self.n_jobs} batch_size={self.batch_size} '
                f'pickle_results={do_pickle} tasks_len={_maybe_len(tasks)}',
            )

        # Local path (no pool).
        if (self.mp_context is None) or (self.n_jobs == 0):
            if self.verbose:
                _LOG_DEBUG('Parallel(local): executing locally')
            if self.initializer:
                self.initializer()
            it = map(_invoke, tasks)
            if progress:
                it = progress(it)
            out = list(it)
            if self.verbose:
                _LOG_DEBUG(f'Parallel(local): done results={len(out)}')
            return out

        # Threaded path.
        if self.mp_context == 'threading':
            if self.verbose:
                _LOG_DEBUG('Parallel(threading): creating ThreadPoolExecutor')
            if self.initializer:
                self.initializer()  # run in main thread
            with ThreadPoolExecutor(max_workers=self.n_jobs) as ex:
                _active_thread_executors.add(ex)
                try:
                    if do_pickle:
                        it = ex.map(_invoke_then_pickle, tasks, chunksize=self.batch_size)
                        it = (pickle.loads(b) for b in it)
                    else:
                        it = ex.map(_invoke, tasks, chunksize=self.batch_size)
                    if progress:
                        it = progress(it)
                    out = list(it)
                finally:
                    _active_thread_executors.discard(ex)
            if self.verbose:
                _LOG_DEBUG(f'Parallel(threading): done results={len(out)}')
            return out

        # Process path (spawn/fork/forkserver).
        #
        # Validate task picklability before creating the executor. Otherwise a
        # non-pickleable task can fail "correctly" in the caller while still leaving
        # the executor manager thread to trip over teardown in the background.
        tasks = list(map(_validate_process_task_picklable, tasks))

        if self.verbose:
            _LOG_DEBUG('Parallel(process): creating ProcessPoolExecutor')

        ctx = mp.get_context(self.mp_context)
        ex = ProcessPoolExecutor(
            max_workers=self.n_jobs,
            mp_context=ctx,
            initializer=_run,
            initargs=(_worker_init, self.initializer),
        )
        _active_executors.add(ex)

        try:

            if do_pickle:
                iterator = ex.map(_invoke_then_pickle, tasks, chunksize=self.batch_size)
                iterator = (pickle.loads(b) for b in iterator)
            else:
                iterator = ex.map(_invoke, tasks, chunksize=self.batch_size)
            if progress:
                iterator = progress(iterator)
            out = list(iterator)
        except BaseException:
            # Robust immediate teardown on interruption or error.
            _cleanup_executor(ex)
            raise
        else:
            # Clean shutdown on success.
            try:
                ex.shutdown(wait=True)
            finally:
                _active_executors.discard(ex)
            if self.verbose:
                _LOG_DEBUG(f'Parallel(process): done results={len(out)}')
            return out
