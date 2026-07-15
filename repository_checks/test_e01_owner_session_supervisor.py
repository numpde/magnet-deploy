from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import sys
import unittest


SUPERVISOR_PATH = Path(
    "/reviewed-root/models/e_01_jvae_nmrexp/runner/owner_session_supervisor.py"
)
OWNER_LOST_EXIT = 72


class OwnerSessionSupervisorTests(unittest.TestCase):
    def test_preserves_normal_worker_exit_status(self) -> None:
        owner, worker = socket.socketpair()
        with owner, worker:
            supervisor = _start_supervisor(
                worker,
                [sys.executable, __file__, "worker-exit", "7"],
            )
            try:
                worker.close()
                self.assertEqual(supervisor.wait(timeout=2), 7)
            finally:
                owner.close()
                _stop_process(supervisor)

    def test_owner_loss_kills_and_reaps_blocked_worker_without_reading(self) -> None:
        owner, worker = socket.socketpair()
        observer = worker.dup()
        observer.settimeout(1)
        with owner, worker, observer:
            supervisor = _start_supervisor(
                worker,
                [sys.executable, __file__, "worker-block"],
                stdout=subprocess.PIPE,
            )
            worker_pidfd = -1
            try:
                worker.close()
                assert supervisor.stdout is not None
                readable, _, _ = select.select([supervisor.stdout], [], [], 1)
                self.assertTrue(readable, "blocked worker did not report readiness")
                worker_pid = int(supervisor.stdout.readline())
                # Failure cleanup must remain bound to this process rather than
                # signaling a numeric PID that the kernel could later reuse.
                worker_pidfd = os.pidfd_open(worker_pid)

                owner.sendall(b"application-byte")
                owner.close()

                self.assertEqual(supervisor.wait(timeout=2), OWNER_LOST_EXIT)
                self.assertEqual(
                    observer.recv(16, socket.MSG_PEEK),
                    b"application-byte",
                )
            finally:
                owner.close()
                if worker_pidfd >= 0:
                    try:
                        _stop_pidfd(worker_pidfd)
                    finally:
                        os.close(worker_pidfd)
                _stop_process(supervisor)


def _start_supervisor(
    owner_session: socket.socket,
    worker_argv: list[str],
    *,
    stdout: int | None = None,
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            sys.executable,
            __file__,
            "supervise",
            str(owner_session.fileno()),
            *worker_argv,
        ],
        pass_fds=(owner_session.fileno(),),
        stdout=stdout,
        text=True,
    )


def _load_supervisor():
    spec = importlib.util.spec_from_file_location(
        "e01_owner_session_supervisor",
        SUPERVISOR_PATH,
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SUPERVISOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_helper(argv: list[str]) -> int:
    mode, *arguments = argv
    if mode == "worker-exit":
        return int(arguments[0])
    if mode == "worker-block":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print(os.getpid(), flush=True)
        while True:
            signal.pause()
    if mode == "supervise":
        module = _load_supervisor()
        try:
            return module.supervise_owned_worker(
                owner_session_fd=int(arguments[0]),
                worker_argv=arguments[1:],
                terminate_grace_seconds=0.05,
                kill_wait_seconds=1,
            )
        except module.OwnerSessionLost as error:
            if error.worker_returncode != -signal.SIGKILL:
                return 73
            return OWNER_LOST_EXIT
    raise ValueError(f"unknown helper mode: {mode}")


def _stop_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=0.5)


def _stop_pidfd(pidfd: int) -> None:
    try:
        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    except ProcessLookupError:
        pass


if __name__ == "__main__" and len(sys.argv) > 1:
    raise SystemExit(_run_helper(sys.argv[1:]))
