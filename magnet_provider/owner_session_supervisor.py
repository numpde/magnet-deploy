"""Prepare private lifetime resources and invoke the SDK's sole child owner."""

import logging
import os
import sys

from provider_core.runner import LOCK_NAME, main as run_supervisor

from magnet_provider import runner_lifecycle
from magnet_provider.owner_session_endpoint import open_owner_session_directory


def _prepare_private_directory(path):
    try:
        os.mkdir(path, mode=0o700)
    except FileExistsError:
        pass


def main(*, role, socket_path, scratch_path, status_path):
    parent, _name = open_owner_session_directory(socket_path)
    try:
        _prepare_private_directory(scratch_path)
        _prepare_private_directory(status_path)
        try:
            descriptor = os.open(
                LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600, dir_fd=parent,
            )
        except FileExistsError:
            # SDK admission validates the existing lock before taking its lease.
            pass
        else:
            try:
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
        logging.basicConfig(level=logging.INFO)
        return run_supervisor([
            "--role", role, "--socket", socket_path,
            "--scratch", scratch_path, "--status-directory", status_path,
            "--owner-session-lifetime",
            "--startup-seconds", str(runner_lifecycle.STARTUP_SECONDS),
            "--terminate-seconds", str(runner_lifecycle.TERMINATE_SECONDS),
            "--kill-seconds", str(runner_lifecycle.KILL_SECONDS),
            "--cleanup-seconds", str(runner_lifecycle.CLEANUP_SECONDS),
            *sys.argv[1:],
        ])
    finally:
        os.close(parent)
