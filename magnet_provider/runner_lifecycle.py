"""Bound the shared native supervisor and its producer retirement observer."""

STARTUP_SECONDS = 45
TERMINATE_SECONDS = 5
KILL_SECONDS = 5
CLEANUP_SECONDS = 5
RETIREMENT_SECONDS = TERMINATE_SECONDS + KILL_SECONDS + CLEANUP_SECONDS + 5


def observation_seconds():
    """Leave most of the original retirement allowance for stop and cleanup."""
    return RETIREMENT_SECONDS / 5
