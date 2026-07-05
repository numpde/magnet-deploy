import os
import resource
import time
from typing import NamedTuple

from magnet.twig2 import get_logger

log = get_logger("magnet")


def in_screen_or_tmux() -> bool:
    return "STY" in os.environ or "TMUX" in os.environ


def get_ulimit():
    """Check and log the current soft and hard file descriptor (ulimit -n) limits."""
    (soft, hard) = resource.getrlimit(resource.RLIMIT_NOFILE)
    return NamedTuple("Ulimit", [("soft", int), ("hard", int)])(soft, hard)


def default_checks():
    if not in_screen_or_tmux():
        log.critical(f"No screen/tmux detected, consider using it for long-running jobs")
        time.sleep(1)

    if (ulimit := get_ulimit()).soft < (min_expected := 2 ** 12):
        log.critical(
            f"Soft limit is low for multiprocessing ({ulimit.soft=} < {min_expected=}). "
            f"Consider running: `ulimit -n 65536` in your shell or updating /etc/security/limits.conf.",
        )
        time.sleep(1)
    else:
        log.debug(f"File descriptor {ulimit.soft=} looks good for parallel data loading.")

    if __debug__:
        log.warning(f"Running in standard mode (without -O flag ).")
    else:
        log.debug("Running in optimized mode (with -O).")


def fd_count():
    return len(os.listdir(f"/proc/{os.getpid()}/fd"))
