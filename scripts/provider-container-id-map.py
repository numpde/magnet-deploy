#!/usr/bin/env python3
"""Resolve selected IDs through one live local provider container's host map."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import sys
import time


_MAX_ID = (1 << 32) - 1
_MAX_MAP_BYTES = 4096
_MAX_PROC_STAT_BYTES = 4096
_PROCESS_RETIREMENT_SECONDS = 5
_NS_GET_NSTYPE = 0xB703
# Linux UAPI USER_NS_INIT_INO and PID_NS_INIT_INO from linux/nsfs.h.
_INITIAL_USER_NAMESPACE_INODE = 0xEFFFFFFD
_INITIAL_PID_NAMESPACE_INODE = 0xEFFFFFFC


class IdentityMapRejected(ValueError):
    """The host caller or selected process does not provide a verifiable ID map."""


def require_initial_user_and_pid_namespaces() -> None:
    """Require host coordinates before interpreting Engine PIDs and ID maps."""
    for path, expected_type, expected_inode, description in (
        ("/proc/self/ns/user", os.CLONE_NEWUSER, _INITIAL_USER_NAMESPACE_INODE, "user"),
        ("/proc/self/ns/pid", os.CLONE_NEWPID, _INITIAL_PID_NAMESPACE_INODE, "PID"),
    ):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
            try:
                namespace_type = fcntl.ioctl(descriptor, _NS_GET_NSTYPE)
                namespace_inode = os.fstat(descriptor).st_ino
            finally:
                os.close(descriptor)
        except OSError as cause:
            raise IdentityMapRejected(
                f"the map reader's initial {description} namespace could not be verified"
            ) from cause
        if namespace_type != expected_type or namespace_inode != expected_inode:
            raise IdentityMapRejected(
                f"the map reader is not in the initial {description} namespace"
            )


def process_start_time(proc_root: Path, pid: int) -> tuple[int, bytes]:
    if type(pid) is not int or pid <= 0:
        raise IdentityMapRejected("the selected process ID is invalid")
    try:
        raw = (proc_root / str(pid) / "stat").read_bytes()
    except OSError as cause:
        raise IdentityMapRejected("the selected process identity could not be read") from cause
    if len(raw) > _MAX_PROC_STAT_BYTES:
        raise IdentityMapRejected("the selected process status exceeds its read bound")
    closing = raw.rfind(b")")
    fields = raw[closing + 2:].split() if closing >= 0 else []
    if closing < 0 or len(fields) <= 19:
        raise IdentityMapRejected("the selected process status is malformed")
    try:
        start_time = int(fields[19], 10)
    except ValueError as cause:
        raise IdentityMapRejected("the selected process start time is malformed") from cause
    if start_time < 0:
        raise IdentityMapRejected("the selected process start time is invalid")
    return start_time, fields[0]


def require_process_retired(proc_root: Path, pid: int, start_time: int) -> None:
    if type(start_time) is not int or start_time < 0:
        raise IdentityMapRejected("the selected process retirement identity is invalid")
    deadline = time.monotonic() + _PROCESS_RETIREMENT_SECONDS
    while True:
        try:
            current_start_time, state = process_start_time(proc_root, pid)
        except IdentityMapRejected as cause:
            if isinstance(cause.__cause__, FileNotFoundError):
                return
            raise IdentityMapRejected("the selected process retirement could not be verified") from cause
        if current_start_time != start_time or state in {b"Z", b"X"}:
            return
        if time.monotonic() >= deadline:
            raise IdentityMapRejected("the selected process remains after container removal")
        time.sleep(0.05)


def parse_id_map(contents: bytes) -> tuple[tuple[int, int, int], ...]:
    if len(contents) > _MAX_MAP_BYTES:
        raise IdentityMapRejected("the kernel identity map exceeds its size limit")
    try:
        lines = contents.decode("ascii").splitlines()
    except UnicodeDecodeError as cause:
        raise IdentityMapRejected("the kernel identity map is not ASCII") from cause
    if not lines or len(lines) > 5:
        raise IdentityMapRejected("the kernel identity map has an unsupported number of ranges")

    ranges: list[tuple[int, int, int]] = []
    for line in lines:
        fields = line.split()
        if len(fields) != 3 or any(re.fullmatch(r"[0-9]+", field) is None for field in fields):
            raise IdentityMapRejected("the kernel identity map contains a malformed range")
        namespace_start, host_start, length = map(int, fields)
        if (length < 1 or namespace_start + length - 1 > _MAX_ID
                or host_start + length - 1 > _MAX_ID):
            raise IdentityMapRejected("the kernel identity map contains an invalid range")
        ranges.append((namespace_start, host_start, length))

    for index, (namespace_start, host_start, length) in enumerate(ranges):
        namespace_end = namespace_start + length
        host_end = host_start + length
        for other_namespace, other_host, other_length in ranges[index + 1:]:
            if (namespace_start < other_namespace + other_length and other_namespace < namespace_end
                    or host_start < other_host + other_length and other_host < host_end):
                raise IdentityMapRejected("the kernel identity map contains overlapping ranges")
    return tuple(ranges)


def namespace_to_host(ranges: tuple[tuple[int, int, int], ...], identity: int) -> int:
    matches = [host + identity - namespace for namespace, host, length in ranges
               if namespace <= identity < namespace + length]
    if len(matches) != 1:
        raise IdentityMapRejected("a required container identity is not mapped exactly once")
    return matches[0]


def host_to_namespace(ranges: tuple[tuple[int, int, int], ...], identity: int) -> int:
    matches = [namespace + identity - host for namespace, host, length in ranges
               if host <= identity < host + length]
    if len(matches) != 1:
        raise IdentityMapRejected("the operator identity is not mapped exactly once")
    return matches[0]


def _read_process_argument(proc_directory: Path, token: str) -> bytes:
    try:
        command_line = (proc_directory / "cmdline").read_bytes()
    except OSError as cause:
        raise IdentityMapRejected("the selected probe process could not be verified") from cause
    if len(command_line) > 65536 or token.encode("ascii") not in command_line.split(b"\0"):
        raise IdentityMapRejected("the selected process is not the provider identity probe")
    return command_line


def resolve_process_identity_map(
    proc_root: Path,
    pid: int,
    token: str,
    *,
    provider_uid: int,
    provider_gid: int,
    operator_uid: int,
    operator_gid: int,
) -> dict[str, int]:
    if (pid < 1 or re.fullmatch(r"[0-9a-f]{48}", token) is None
            or any(type(value) is not int or value < 0 or value > _MAX_ID
                   for value in (provider_uid, provider_gid, operator_uid, operator_gid))):
        raise IdentityMapRejected("the selected probe identity is malformed")
    require_initial_user_and_pid_namespaces()
    proc_directory = proc_root / str(pid)
    before = _read_process_argument(proc_directory, token)
    try:
        uid_contents = (proc_directory / "uid_map").read_bytes()
        gid_contents = (proc_directory / "gid_map").read_bytes()
    except OSError as cause:
        raise IdentityMapRejected("the selected process identity maps could not be read") from cause
    uid_ranges = parse_id_map(uid_contents)
    gid_ranges = parse_id_map(gid_contents)
    after = _read_process_argument(proc_directory, token)
    try:
        if ((proc_directory / "uid_map").read_bytes() != uid_contents
                or (proc_directory / "gid_map").read_bytes() != gid_contents):
            raise IdentityMapRejected("the selected process identity maps changed during inspection")
    except OSError as cause:
        raise IdentityMapRejected("the selected process identity maps could not be rechecked") from cause
    if before != after:
        raise IdentityMapRejected("the selected process changed during identity inspection")

    return {
        "provider_host_uid": namespace_to_host(uid_ranges, provider_uid),
        "provider_host_gid": namespace_to_host(gid_ranges, provider_gid),
        "operator_container_uid": host_to_namespace(uid_ranges, operator_uid),
        "operator_container_gid": host_to_namespace(gid_ranges, operator_gid),
    }


def main(arguments: list[str]) -> int:
    if arguments == ["require-initial-namespaces"]:
        try:
            require_initial_user_and_pid_namespaces()
            return 0
        except IdentityMapRejected as cause:
            print(f"Cannot verify the selected-engine map reader's host namespaces: {cause}.", file=sys.stderr)
            return 2
    if len(arguments) == 2 and arguments[0] == "process-start-time":
        try:
            require_initial_user_and_pid_namespaces()
            start_time, state = process_start_time(Path("/proc"), int(arguments[1]))
            sys.stdout.write(f"{start_time}\n")
            return 0
        except (IdentityMapRejected, ValueError) as cause:
            print(f"Cannot inspect the selected Engine probe process identity: {cause}.", file=sys.stderr)
            return 2
    if len(arguments) == 3 and arguments[0] == "require-process-retired":
        try:
            require_initial_user_and_pid_namespaces()
            require_process_retired(Path("/proc"), int(arguments[1]), int(arguments[2]))
            return 0
        except (IdentityMapRejected, ValueError) as cause:
            print(f"Cannot confirm selected Engine probe process retirement: {cause}.", file=sys.stderr)
            return 2
    if len(arguments) != 6:
        print(
            "Usage: provider-container-id-map.py require-initial-namespaces | "
            "process-start-time PID | require-process-retired PID START_TIME | "
            "PID TOKEN PROVIDER_UID PROVIDER_GID OPERATOR_UID OPERATOR_GID",
            file=sys.stderr,
        )
        return 2
    try:
        pid = int(arguments[0])
        provider_uid, provider_gid, operator_uid, operator_gid = map(int, arguments[2:])
        identities = resolve_process_identity_map(
            Path("/proc"), pid, arguments[1], provider_uid=provider_uid,
            provider_gid=provider_gid, operator_uid=operator_uid, operator_gid=operator_gid,
        )
    except (IdentityMapRejected, ValueError) as cause:
        print(f"Cannot determine provider container identities: {cause}.", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(identities, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
