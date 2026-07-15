"""Linux process fence for one E01 serving worker; it owns no wire bytes."""

from __future__ import annotations

import math
import os
import select
import subprocess
import sys
from collections.abc import Sequence


class OwnerSessionLost(RuntimeError):
    def __init__(self, worker_returncode: int) -> None:
        super().__init__("owner session lost")
        self.worker_returncode = worker_returncode


class WorkerTerminationTimeout(RuntimeError):
    pass


def supervise_owned_worker(
    *,
    owner_session_fd: int,
    worker_argv: Sequence[str],
    terminate_grace_seconds: float,
    kill_wait_seconds: float,
) -> int:
    """Run one worker only while its owning stream remains connected."""
    if isinstance(worker_argv, str):
        raise TypeError("worker_argv must be an argument sequence, not a string")
    argv = tuple(worker_argv)
    if not argv or not argv[0] or any(not isinstance(value, str) for value in argv):
        raise ValueError("worker_argv requires strings and a non-empty executable")
    _require_timeout("terminate_grace_seconds", terminate_grace_seconds, allow_zero=True)
    _require_timeout("kill_wait_seconds", kill_wait_seconds, allow_zero=False)

    # Register before spawning so an invalid owner descriptor cannot leave a
    # worker behind. The watchdog observes only hangup/error bits; application
    # bytes remain exclusively owned by the worker on the shared descriptor.
    with select.epoll() as events:
        events.register(
            owner_session_fd,
            select.EPOLLRDHUP | select.EPOLLHUP | select.EPOLLERR,
        )
        worker = subprocess.Popen(
            argv,
            close_fds=True,
            pass_fds=(owner_session_fd,),
        )
        pidfd = -1
        try:
            pidfd = os.pidfd_open(worker.pid)
            events.register(pidfd, select.EPOLLIN)
            observed = dict(events.poll())
            if observed.get(owner_session_fd, 0):
                returncode = _terminate_worker(
                    worker,
                    terminate_grace_seconds=terminate_grace_seconds,
                    kill_wait_seconds=kill_wait_seconds,
                )
                raise OwnerSessionLost(returncode)
            if pidfd not in observed:
                raise RuntimeError("watchdog returned without an owner or worker event")
            return worker.wait()
        except WorkerTerminationTimeout:
            # SIGKILL and the complete reap bound were already spent. A second
            # cleanup attempt would silently double the caller's hard limit.
            raise
        except BaseException:
            if worker.poll() is None:
                _terminate_worker(
                    worker,
                    terminate_grace_seconds=0,
                    kill_wait_seconds=kill_wait_seconds,
                )
            raise
        finally:
            if pidfd >= 0:
                os.close(pidfd)


def _terminate_worker(
    worker: subprocess.Popen[bytes],
    *,
    terminate_grace_seconds: float,
    kill_wait_seconds: float,
) -> int:
    if worker.poll() is not None:
        return worker.returncode
    worker.terminate()
    try:
        return worker.wait(timeout=terminate_grace_seconds)
    except subprocess.TimeoutExpired:
        worker.kill()
    try:
        return worker.wait(timeout=kill_wait_seconds)
    except subprocess.TimeoutExpired as error:
        raise WorkerTerminationTimeout(
            f"worker process {worker.pid} did not terminate"
        ) from error


def _require_timeout(name: str, value: float, *, allow_zero: bool) -> None:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if value < 0 or (value == 0 and not allow_zero):
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{name} must be {qualifier}")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the fence as the container's small pre-model process."""
    arguments = tuple(sys.argv[1:] if argv is None else argv)
    if len(arguments) < 5 or arguments[3] != "--":
        raise SystemExit(
            "usage: owner_session_supervisor.py OWNER_SESSION_FD "
            "TERMINATE_GRACE_SECONDS KILL_WAIT_SECONDS -- WORKER [ARG ...]"
        )
    try:
        return supervise_owned_worker(
            owner_session_fd=int(arguments[0]),
            worker_argv=arguments[4:],
            terminate_grace_seconds=float(arguments[1]),
            kill_wait_seconds=float(arguments[2]),
        )
    except OwnerSessionLost:
        return 72


if __name__ == "__main__":
    raise SystemExit(main())
