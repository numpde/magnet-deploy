"""Script the SDK control port around real scientific fixture streams.

No native child, SCM_RIGHTS transfer or OS reap is claimed here. Those are
qualified by the model-free SDK lifecycle witness. This fixture preserves the
scientific peers used to prove product generation/replay policy.
"""

from contextlib import contextmanager
import socket
import threading
import time
from unittest.mock import patch

from provider_core.runner_session import Retirement, RunnerStartupStopped, RunnerStartupUnavailable
import magnet_provider.native_runner_boot_owner as native_owner


@contextmanager
def scripted_native_sessions():
    sessions = []

    class Session:
        original_exit = None

        def __init__(self, path, *, role, expected_lock_identity, startup_seconds, retirement_seconds):
            self.path, self.role = path, role
            self.generation = "scripted-supervisor-generation"
            self.lock_identity = tuple(expected_lock_identity)
            self.retirement_seconds = retirement_seconds
            self.operation = format(len(sessions) + 1, "032x")
            self.science = None
            self.control_connected = False
            self.retirement = None
            self.connecting = threading.Event()
            self.stopping = threading.Event()
            self.retire_calls = self.close_calls = 0
            sessions.append(self)

        def connect(self, *, deadline):
            self.connecting.set()
            while True:
                if self.stopping.is_set():
                    raise RunnerStartupStopped("Fixture startup stopped before connection")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RunnerStartupUnavailable("Fixture endpoint absent before its startup deadline")
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.settimeout(remaining)
                try:
                    connection.connect(self.path)
                except (FileNotFoundError, ConnectionRefusedError):
                    connection.close()
                    self.stopping.wait(min(0.01, remaining))
                    continue
                except BaseException:
                    connection.close()
                    raise
                self.science = connection
                self.control_connected = True
                return

        def request_stop(self):
            self.stopping.set()

        def mark_interruption(self):
            pass

        def observe_retirement(self, *, deadline=None):
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            if not self.stopping.wait(remaining):
                raise TimeoutError('Fixture retirement was not requested before its deadline')
            if self.science is not None and self.science.fileno() != -1:
                raise AssertionError("Scientific fixture ownership was not closed before native retirement")
            self.retire_calls += 1
            self.retirement = Retirement(returncode=0, scratch_released=True)
            return self.retirement

        def close(self):
            if self.control_connected and self.retirement is None:
                raise AssertionError("Connected fixture ownership was released without retirement")
            self.close_calls += 1

    # The scripted peer's replacement listener waits two seconds. Keep the
    # observation wait short while retaining the original pending read.
    with patch.object(native_owner, "LifecycleSession", Session), patch.object(
        native_owner.runner_lifecycle, "observation_seconds", return_value=0.05,
    ):
        yield sessions
