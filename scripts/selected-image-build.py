#!/usr/bin/env python3
"""Own interface-selected image builds without changing image-input authority.

The deployment caller owns source capture, build arguments and final image
admission. This helper owns one frozen operation envelope, rootless builder,
interface-bound proxy and retirement. Docker control retains host-root
authority; the cooperative proxy is routing, not hostile-code containment.
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import resource
import shutil
import socket
import selectors
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib


# Same official rootless image used by the recorded feasibility proof in
# notes/029_g01_deployment_preparation_20261011.txt. Native acquisition must
# verify this digest; it is not a mutable tag or a replacement Dockerfile pin.
BUILDER_IMAGE = "docker.io/moby/buildkit@sha256:946cf909534b789c9b84af75e6d4f8cb23c3b9cb387daec5ba0f4878a3e4647c"
PLATFORM = "linux/amd64"
MAX_POLICY_BYTES = 8192
MAX_COMMAND_LOG_BYTES = 8 * 1024 * 1024
MAX_COMMAND_RESULT_BYTES = 1024 * 1024


def native_file_limit():
    """Bound each native child file to 16 GiB, not total archive/cache storage."""
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 ** 3, 16 * 1024 ** 3))


class BuildError(Exception):
    """A safe operator diagnostic; never wrap raw subprocess or input text."""


def read_host_policy(path: Path) -> str:
    """Read the host-local AppArmor choice, not a second interface selector."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        raise BuildError(
            "Cannot prepare the selected image build: the host policy file could not be opened. "
            "Provide a regular, operator-owned state/image-build.toml file; no build was started."
        ) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise BuildError(
                "Cannot prepare the selected image build: the host policy must be a regular "
                "file owned by this operator and not writable by other users. No build was started."
            )
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_POLICY_BYTES + 1)
    except OSError:
        raise BuildError(
            "Cannot prepare the selected image build: the host policy could not be read. "
            "Check the operator-owned state/image-build.toml file; no build was started."
        ) from None
    finally:
        os.close(fd)
    if not raw or len(raw) > MAX_POLICY_BYTES:
        raise BuildError(
            "Cannot prepare the selected image build: the host policy must contain between "
            "1 and 8192 bytes of UTF-8 TOML. No build was started."
        )
    try:
        policy = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise BuildError(
            "Cannot prepare the selected image build: the host policy is not valid UTF-8 TOML. "
            "Correct state/image-build.toml; no build was started."
        ) from None
    if set(policy) != {"schema_id", "apparmor_profile"} or policy.get("schema_id") != "magnet.image-build.v1":
        raise BuildError(
            "Cannot prepare the selected image build: the host policy requires exactly "
            "schema_id = 'magnet.image-build.v1' and apparmor_profile. No build was started."
        )
    profile = policy["apparmor_profile"]
    if not isinstance(profile, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", profile) is None or profile == "unconfined":
        raise BuildError(
            "Cannot prepare the selected image build: apparmor_profile must name a host-loaded "
            "profile, not the literal 'unconfined' override. No build was started."
        )
    # The approved precedent uses the named rootlesskit profile. Its policy can
    # itself be unconfined; this grammar does not establish host policy loading
    # or confinement. The worker must inspect the actual container setting.
    return profile


def docker_environment(*, home: str, docker_path: Path, docker_config: Path,
                       buildx_config: Path, endpoint: str) -> dict[str, str]:
    """Construct, rather than scrub, the frozen Docker child environment.

    The operation owns these directories. docker_path contains only the
    admitted Docker executable symlink, excluding PATH credential helpers even
    with an empty auth file. HOME is the operator's real home, never a fake one.
    The same returned environment must reach the caller's final image resolver.
    """
    socket_path = endpoint.removeprefix("unix://")
    if not endpoint.startswith("unix:///") or "\x00" in endpoint or not Path(socket_path).is_absolute():
        raise BuildError(
            "Cannot prepare the selected image build: this path requires an explicit local "
            "Unix Docker endpoint. No build was started."
        )
    return {
        "HOME": home,
        "PATH": str(docker_path),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DOCKER_HOST": endpoint,
        "DOCKER_CONFIG": str(docker_config),
        "BUILDX_CONFIG": str(buildx_config),
    }


def cache_key(checkout: Path, engine_id: str) -> str:
    """Separate checkout/operator/engine/builder caches, not source revisions."""
    coordinates = [str(checkout.resolve(strict=True)), os.getuid(), engine_id, BUILDER_IMAGE, PLATFORM]
    return hashlib.sha256(json.dumps(coordinates, separators=(",", ":")).encode()).hexdigest()


def require_unit_owner(*, observed_start: list[str], observed_stop: list[str],
                       expected_start: list[str], expected_stop: list[str]) -> None:
    """Admit manager-decoded argv before any operation-specific stop or join.

    Both expected commands include the frozen operation path/token. A stable
    cache/unit name, launch timeout or absent result is not ownership evidence.
    The manager reader must supply native structured argv, not shell-split text.
    """
    if not expected_start or not expected_stop or observed_start != expected_start or observed_stop != expected_stop:
        raise BuildError(
            "Cannot stop or join the selected build operation: the service manager did not "
            "confirm its exact launch and cleanup commands. No stop was requested; retain "
            "the operation files and inspect the recorded service before retrying."
        )


def record_cache_mutation(fence: Path, *, operation: str, mutation: str, image_id: str | None) -> None:
    """Fence a cache under its lease before a create/remove can become uncertain.

    This record belongs to the cache, not just the random operation directory.
    After dispatch it must survive a failed unit. An empty listing cannot prove
    that an earlier timed-out daemon mutation will not complete afterward.
    Before dispatch, failed preparation can roll back its own fence. After
    dispatch, clearing requires operation-bound reconciliation in cleanup.
    Every cooperating fence reader, writer and remover must hold the same
    exclusive cache lease; this is not hostile filesystem isolation.
    """
    if re.fullmatch(r"[0-9a-f]{32}", operation) is None or mutation not in {"create", "remove", "reserved"} or \
            (image_id is not None if mutation == "reserved" else not is_digest(image_id)):
        raise BuildError("Cannot record the selected build mutation: its operation identity, mutation or image identity is invalid. No daemon mutation was requested.")
    try:
        fd = os.open(fence, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        raise BuildError(
            "Cannot reuse the selected builder cache: an earlier daemon mutation still needs "
            "reconciliation. No new builder was requested. Retain its operation files and "
            "establish that operation's retirement before retrying."
        ) from None
    except OSError:
        raise BuildError("Cannot record the selected build mutation: its cache fence could not be created. No daemon mutation was requested.") from None
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            value = {"operation": operation, "mutation": mutation}
            if mutation != "reserved":
                value["image_id"] = image_id
            stream.write(json.dumps(value, separators=(",", ":")).encode())
            stream.flush()
            os.fsync(stream.fileno())
        fsync_parent(fence)
    except OSError:
        # Keep the original descriptor open: a saved inode number alone could
        # be recycled after replacement. The exclusive cache lease serializes
        # cooperating fence owners. This check rejects an already replaced
        # fence, not concurrent namespace changes outside that lease.
        try:
            created = os.fstat(fd)
            present = os.stat(fence, follow_symlinks=False)
            if (created.st_dev, created.st_ino) != (present.st_dev, present.st_ino):
                raise OSError("The preparatory fence was replaced")
            fence.unlink()
            fsync_parent(fence)
        except OSError:
            raise BuildError(
                "Cannot prepare the selected build mutation: fence persistence failed and "
                "preparatory fence removal could not be confirmed. This create/remove request "
                "was not sent. Retain the operation evidence and inspect the cache fence before retrying."
            ) from None
        raise BuildError(
            "Cannot prepare the selected build mutation: the cache fence could not be persisted. "
            "Its newly created preparatory fence was removed; this create/remove request was not sent. "
            "Check available storage and retry."
        ) from None
    finally:
        os.close(fd)


def fsync_parent(path: Path) -> None:
    """Publish fence creation/removal durably before its owner changes phase."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def is_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def unique_json_fields(pairs):
    """Reject duplicate fields instead of silently choosing a journal fact."""
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate JSON field")
        fields[key] = value
    return fields


def require_private_fd(fd, *, directory=False):
    info = os.fstat(fd)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Cache state must be private and operator-owned")


def read_private_record(path, *, directory_fd=None, sync=False):
    """Read one complete private record; resync admitted retirement evidence."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        require_private_fd(fd)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(8193)
        if len(raw) > 8192:
            raise ValueError("Oversized operation record")
        value = json.loads(raw, object_pairs_hook=unique_json_fields)
        if sync:
            os.fsync(fd)
        return value
    finally:
        os.close(fd)


class BuilderCache:
    """One lease and one fence for the complete lifetime of a builder.

    reserved -> create/no-CID -> create/CID -> remove/CID -> retired -> receipt -> clear.
    An empty listing cannot resolve create/no-CID. After remove/CID intent,
    fresh absence of that immutable CID on the admitted engine can resolve a
    removal whose response/publication was lost. Native ownership, posture and
    absence checks belong to the worker/cleanup caller, not this local journal.
    """

    def __init__(self, directory: Path, operation: str):
        self.directory = directory
        self.operation = operation
        self._directory_fd = None
        self._lease_fd = None

    def __enter__(self):
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            self._directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            require_private_fd(self._directory_fd, directory=True)
            self._lease_fd = os.open("lease", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self._directory_fd)
            require_private_fd(self._lease_fd)
            fcntl.flock(self._lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._require_lease()
        except (OSError, ValueError, BuildError):
            self.__exit__(None, None, None)
            raise BuildError(
                "Cannot acquire the selected builder cache: its private lease is unavailable, "
                "changed or already held. No new builder was requested; let its existing operation finish."
            ) from None
        return self

    def __exit__(self, *_):
        try:
            if self._lease_fd is not None:
                os.close(self._lease_fd)
        finally:
            self._lease_fd = None
            if self._directory_fd is not None:
                os.close(self._directory_fd)
                self._directory_fd = None

    def _require_lease(self):
        if self._lease_fd is None or self._directory_fd is None:
            raise BuildError("Cannot change the builder cache: its exclusive lease is not held. No further daemon request is authorized.")
        try:
            for fd, path, parent in ((self._directory_fd, self.directory, None), (self._lease_fd, "lease", self._directory_fd)):
                opened = os.fstat(fd)
                current = os.stat(path, dir_fd=parent, follow_symlinks=False)
                if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                    raise OSError("The cache directory or lease was replaced")
        except OSError:
            raise BuildError("Cannot change the builder cache: its directory or lease is unavailable or was replaced. No further daemon request is authorized; retain the operation evidence.") from None

    def read(self):
        self._require_lease()
        try:
            value = read_private_record("fence.json", directory_fd=self._directory_fd)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise BuildError("Cannot read the builder-cache fence: its private record is unreadable or invalid. No further daemon request is authorized; retain the operation evidence.") from None
        try:
            keys = {"operation", "mutation", "image_id"}
            if value == {"operation": self.operation, "mutation": "reserved"} or \
                    value == {"operation": self.operation, "mutation": "retired", "outcome": "no_builder"}:
                return value
            if not isinstance(value, dict) or set(value) not in (keys, keys | {"container_id"}) or \
                    value["operation"] != self.operation or not isinstance(value["mutation"], str) or \
                    value["mutation"] not in {"create", "remove", "retired"} or not is_digest(value["image_id"]) or \
                    ("container_id" in value and not self._valid_cid(value["container_id"])) or \
                    (value["mutation"] in {"remove", "retired"} and "container_id" not in value):
                raise ValueError("Invalid or foreign cache journal")
            return value
        except (OSError, ValueError, BuildError):
            raise BuildError(
                "Cannot reconcile the builder cache: its fence is invalid, unreadable or belongs to another operation. "
                "No further daemon request is authorized; retain the fence and the existing operation evidence."
            ) from None

    @staticmethod
    def _valid_cid(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    def begin(self, image_id: str):
        self._require_lease()
        value = self.read()
        if value == {"operation": self.operation, "mutation": "reserved"}:
            if not is_digest(image_id):
                raise BuildError("Cannot prepare builder creation: its admitted image identity is invalid. No builder was requested.")
            self._replace({"operation": self.operation, "mutation": "create", "image_id": image_id})
        else:
            record_cache_mutation(self.directory / "fence.json", operation=self.operation, mutation="create", image_id=image_id)

    def reserve(self):
        """Fence ambiguous unit dispatch before a worker can acquire an image."""
        self._require_lease()
        record_cache_mutation(self.directory / "fence.json", operation=self.operation, mutation="reserved", image_id=None)

    def acknowledge_creation(self, container_id: str):
        """Bind a positive native receipt or inspected recovery to this intent."""
        value = self.read()
        if value is None or value["mutation"] != "create" or not self._valid_cid(container_id) or \
                value.get("container_id", container_id) != container_id:
            raise BuildError("Cannot admit builder creation: its receipt does not match this operation's create intent. Retain the cache fence; no removal was requested.")
        self._replace({**value, "container_id": container_id})

    def begin_removal(self, container_id: str):
        value = self.read()
        if value is None or value["mutation"] not in {"create", "remove"} or value.get("container_id") != container_id:
            raise BuildError("Cannot prepare builder removal: this operation has no matching admitted container. Retain the cache fence; no removal was requested.")
        self._replace({**value, "mutation": "remove"})

    def _replace(self, value):
        self._require_lease()
        temporary = ".fence." + secrets.token_hex(16)
        fd = None
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self._directory_fd)
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(json.dumps(value, separators=(",", ":")).encode())
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, "fence.json", src_dir_fd=self._directory_fd, dst_dir_fd=self._directory_fd)
            os.fsync(self._directory_fd)
        except OSError:
            raise BuildError(
                "Cannot persist the builder-cache transition: its blocking fence may contain the previous or updated state. "
                "No later daemon request is authorized; retain the operation evidence and reread the fence during reconciliation."
            ) from None
        finally:
            if fd is not None:
                os.close(fd)
                try:
                    os.unlink(temporary, dir_fd=self._directory_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    raise BuildError("Cannot finish builder-cache persistence: an owned temporary journal could not be removed. Retain the operation evidence; no later daemon request is authorized.") from None

    def finish_removal(self, container_id: str, receipt: Path, *, image_id: str):
        """Publish retirement before clearing; caller must freshly confirm absence."""
        value = self.read()
        if not self._valid_cid(container_id) or not is_digest(image_id) or (value is not None and (
                value["mutation"] not in {"remove", "retired"} or value.get("container_id") != container_id or value["image_id"] != image_id)):
            raise BuildError("Cannot confirm builder retirement: this operation has no matching removal intent. Retain the cache fence and operation evidence.")
        expected = {"operation": self.operation, "mutation": "retired", "image_id": image_id, "container_id": container_id}
        if value is not None and value["mutation"] == "remove":
            self._replace(expected)
        self._publish_retirement(expected, receipt, fence_present=value is not None)

    def finish_reservation(self, receipt: Path):
        """Caller must first prove unit/client retirement, not unit absence."""
        value = self.read()
        expected = {"operation": self.operation, "mutation": "retired", "outcome": "no_builder"}
        if value not in (None, {"operation": self.operation, "mutation": "reserved"}, expected):
            raise BuildError("Cannot retire the build reservation: it advanced to a builder intent. Retain the operation evidence and reconcile the builder first.")
        if value is not None and value["mutation"] == "reserved":
            self._replace(expected)
        self._publish_retirement(expected, receipt, fence_present=value is not None)

    def _publish_retirement(self, expected, receipt, *, fence_present):
        parent_fd = None
        try:
            parent_fd = os.open(receipt.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            require_private_fd(parent_fd, directory=True)
            if fence_present:
                try:
                    os.link("fence.json", receipt.name, src_dir_fd=self._directory_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                except FileExistsError:
                    pass
            if read_private_record(receipt.name, directory_fd=parent_fd, sync=True) != expected:
                raise ValueError("Foreign retirement receipt")
            os.fsync(parent_fd)
        except (OSError, ValueError):
            raise BuildError("Cannot publish builder retirement: its operation receipt could not be durably admitted. Retain the operation evidence and any remaining cache fence; do not report cleanup success.") from None
        finally:
            if parent_fd is not None:
                os.close(parent_fd)
        try:
            if fence_present:
                os.unlink("fence.json", dir_fd=self._directory_fd)
            os.fsync(self._directory_fd)
        except OSError:
            raise BuildError(
                "Builder retirement was confirmed, but cache-fence removal or its durability could not be confirmed. "
                "The retirement receipt remains; reconcile the cache fence before reporting cleanup success."
            ) from None


def retire_client(process: subprocess.Popen, *, grace_seconds: float) -> None:
    """Retire this unreaped client's process group, not a Docker daemon effect.

    The leader remains unreaped until group signaling ends, so its PID cannot
    be reused as an unrelated group's identity. The enclosing user service
    must separately retire its entire cgroup, including detached descendants.
    """
    try:
        if grace_seconds:
            os.killpg(process.pid, signal.SIGTERM)
            deadline = time.monotonic() + grace_seconds
            while time.monotonic() < deadline:
                if os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                    break
                time.sleep(0.02)
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=5)


def run_native(argv: list[str], *, environment: dict[str, str], directory: Path,
               log: Path, operation: str, timeout_seconds: float,
               capture_output: bool = False) -> bytes:
    """Drain a bounded client's output without turning truncation into evidence.

    Private logs keep at most 8 MiB; commands still drain to EOF. Native JSON
    evidence must fit the separate 1 MiB return limit or fail. Linux WNOWAIT
    observes completion without reaping before process-group retirement:
    https://docs.python.org/3.12/library/os.html#os.waitid
    A timeout or killed CLI does not establish cancellation of daemon work.
    """
    deadline = time.monotonic() + timeout_seconds
    process = None
    pipe = None
    result = bytearray()
    logged = 0
    overflow = False
    primary = None
    try:
        fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as output:
            if time.monotonic() >= deadline:
                raise TimeoutError("The native client deadline elapsed before dispatch")
            process = subprocess.Popen(argv, env=environment, cwd=directory,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True, preexec_fn=native_file_limit)
            pipe = process.stdout
            with selectors.DefaultSelector() as reader:
                os.set_blocking(process.stdout.fileno(), False)
                reader.register(process.stdout, selectors.EVENT_READ)
                completion = None
                while reader.get_map() or completion is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("The native client deadline elapsed")
                    if reader.get_map():
                        for key, _ in reader.select(min(remaining, 0.05)):
                            chunk = os.read(key.fd, 8192)
                            if not chunk:
                                reader.unregister(key.fileobj)
                                continue
                            retained = chunk[:max(0, MAX_COMMAND_LOG_BYTES - logged)]
                            output.write(retained)
                            logged += len(retained)
                            if capture_output:
                                available = max(0, MAX_COMMAND_RESULT_BYTES - len(result))
                                result.extend(chunk[:available])
                                overflow |= len(chunk) > available
                    else:
                        time.sleep(min(remaining, 0.02))
                    if completion is None:
                        completion = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                # EOF alone is not completion. Even after failure the leader
                # stays unreaped until owned group cleanup has been signaled.
                failed = completion.si_code != os.CLD_EXITED or completion.si_status != 0
            retire_client(process, grace_seconds=0)
            process = None
            if failed:
                raise BuildError(
                    f"Cannot complete selected build {operation}: the native client reported failure. "
                    "Private diagnostics remain in the operation log; any daemon effects need separate reconciliation."
                )
            if overflow:
                raise BuildError(
                    f"Cannot confirm selected build {operation}: native evidence exceeded the 1 MiB limit. "
                    "Its truncated output was not admitted; retain the operation files for inspection."
                )
    except TimeoutError:
        primary = BuildError(
            f"Cannot complete selected build {operation}: its client deadline elapsed. "
            "Retain the operation files; stopping the client does not prove that daemon work was canceled."
        )
        raise primary from None
    except OSError:
        primary = BuildError(
            f"Cannot complete selected build {operation}: its client or private log could not be accessed. "
            "Retain the operation files; any daemon effects need separate reconciliation."
        )
        raise primary from None
    except BaseException as error:
        primary = error
        raise
    finally:
        failures = []
        if process is not None:
            try:
                retire_client(process, grace_seconds=5)
            except (OSError, subprocess.TimeoutExpired) as error:
                failure = BuildError(f"Cannot retire the client after selected build {operation}: termination could not be confirmed. Retain the operation files; daemon effects require separate reconciliation.")
                failure.__cause__ = error
                failures.append(failure)
            except BaseException as error:
                failures.append(error)
        # Closure still runs after a retirement failure; neither result may
        # erase the command failure or the other required cleanup result.
        if pipe is not None:
            try:
                pipe.close()
            except OSError as error:
                failure = BuildError(f"Cannot release the output pipe after selected build {operation}: pipe cleanup failed. Retain the operation files; confirm client retirement separately before retrying.")
                failure.__cause__ = error
                failures.append(failure)
            except BaseException as error:
                failures.append(error)
        if failures:
            if primary is not None:
                raise BaseExceptionGroup("Native client operation and cleanup failed", [primary, *failures]) from None
            if len(failures) == 1:
                raise failures[0]
            raise BaseExceptionGroup("Native client cleanup failed", failures) from None
    return bytes(result)


def decode_unit_command(raw: bytes) -> list[str]:
    """Read native manager argv, never shell-split systemctl's display format.

    Service.ExecStart/ExecStopPost use a(sasbttttuii); busctl --json=short
    preserves that signature. Verified against the installed systemd 255 API:
    https://www.freedesktop.org/software/systemd/man/255/org.freedesktop.systemd1.html
    Exactly one command is allowed; an additional cleanup command is a different
    operation contract and cannot confer authority to stop the unit.
    """
    try:
        message = json.loads(raw, object_pairs_hook=unique_json_fields)
    except (ValueError, UnicodeError):
        message = None
    if not isinstance(message, dict) or set(message) != {"type", "data"} or message["type"] != "a(sasbttttuii)":
        raise BuildError("Cannot confirm build-service ownership: the manager command evidence is invalid. No stop was requested; retain the operation files.")
    commands = message["data"]
    if not isinstance(commands, list) or len(commands) != 1:
        raise BuildError("Cannot confirm build-service ownership: the manager did not report exactly one operation command. No stop was requested; retain the operation files.")
    command = commands[0]
    if not isinstance(command, list) or len(command) != 10:
        raise BuildError("Cannot confirm build-service ownership: the manager command tuple is incomplete. No stop was requested; retain the operation files.")
    executable, argv, ignored, *status = command
    if not isinstance(executable, str) or not isinstance(argv, list) or not argv or \
            any(not isinstance(argument, str) for argument in argv) or argv[0] != executable or \
            ignored is not False or any(type(value) is not int for value in status):
        raise BuildError("Cannot confirm build-service ownership: the manager command fields have invalid types or disagree. No stop was requested; retain the operation files.")
    return argv


def write_new_record(path: Path, value):
    """Publish complete operation evidence exclusively, never a partial receipt."""
    fd, temporary = tempfile.mkstemp(prefix=".record.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(json.dumps(value, separators=(",", ":")).encode())
            stream.flush()
            os.fsync(fd)
        os.link(temporary, path, follow_symlinks=False)
        fsync_parent(path)
    finally:
        os.close(fd)
        Path(temporary).unlink(missing_ok=True)


def require_capture(plan):
    capture = Path(plan["capture"])
    info = capture.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or \
            (info.st_dev, info.st_ino) != (plan["capture_device"], plan["capture_inode"]):
        raise BuildError("Cannot use or remove captured image inputs: their owned directory identity changed. Retain the operation evidence; no capture deletion is authorized.")
    return capture


def native_environment(plan):
    return {"HOME": plan["home"], "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}


def operation_environment(root, plan):
    return docker_environment(home=plan["home"], docker_path=root / "bin", docker_config=root / "docker",
                              buildx_config=root / "buildx", endpoint=plan["docker_host"])


def load_plan(root):
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        require_private_fd(fd, directory=True)
        plan = read_private_record("plan.json", directory_fd=fd)
    finally:
        os.close(fd)
    keys = {"token", "checkout", "capture", "capture_device", "capture_inode", "engine_id", "interface", "apparmor_profile",
            "docker_host", "docker_binary", "podman_binary", "python_binary", "home", "build_argv", "timeout_seconds"}
    if not isinstance(plan, dict) or set(plan) != keys or \
            any(not isinstance(plan[key], str) for key in keys - {"capture_device", "capture_inode", "build_argv", "timeout_seconds"}) or \
            any(type(plan[key]) is not int for key in ("capture_device", "capture_inode", "timeout_seconds")) or \
            re.fullmatch(r"[0-9a-f]{32}", plan["token"]) is None or plan["timeout_seconds"] not in {600, 21600} or \
            not isinstance(plan["build_argv"], list) or not plan["build_argv"] or any(not isinstance(arg, str) or "\x00" in arg for arg in plan["build_argv"]) or \
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", plan["interface"]) is None or \
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", plan["apparmor_profile"]) is None or plan["apparmor_profile"] == "unconfined":
        raise BuildError("Cannot load the selected build operation: its private plan is invalid. Retain the operation files; no launch or cleanup is authorized.")
    require_operation_root(root, plan)
    return plan


def require_operation_root(root, plan):
    checkout = Path(plan["checkout"]).resolve(strict=True)
    expected = checkout / "state/image-builds" / ("operation." + plan["token"])
    if root != expected or root.resolve(strict=True) != expected or root.is_symlink():
        raise BuildError("Cannot use or remove the build operation: its path is outside the canonical checkout-owned operation namespace. No operation-file deletion is authorized.")


def anonymous_registry_policy(home):
    """Admit the native search paths, not a private source/registry conversion.

    containers/image v5.29.2 sysregistriesv2.newConfigWrapperWithHomeDir owns
    main/drop-in selection. Reject helpers conservatively in every consulted
    file; do not invent merged precedence. No ambient config override survives.
    https://github.com/containers/image/blob/v5.29.2/pkg/sysregistriesv2/system_registries_v2.go#L514-L546
    """
    user = Path(home) / ".config/containers"
    main = user / "registries.conf"
    roots = [user / "registries.conf.d"] if main.exists() else [Path("/etc/containers/registries.conf.d"), user / "registries.conf.d"]
    files = [main if main.exists() else Path("/etc/containers/registries.conf")]
    for directory in roots:
        files.extend(sorted(directory.rglob("*.conf")))
    for path in files:
        if not path.exists():
            continue
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.getuid()} or info.st_mode & 0o022:
                raise ValueError("Uncontrolled native registry policy")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Oversized native registry policy")
            config = tomllib.loads(raw.decode("utf-8"))
        finally:
            os.close(fd)
        if config.get("credential-helpers", []) not in ([], ["containers-auth.json"]):
            raise BuildError("Cannot anonymously acquire the pinned builder: native registry policy enables external credential helpers. No pull was requested; use a host policy without those helpers for this lane.")
        registries = config.get("registry", [])
        if not isinstance(registries, list):
            raise ValueError("Unsupported registry policy")
        for registry in registries:
            if not isinstance(registry, dict):
                raise ValueError("Unsupported registry entry")
            prefix = registry.get("prefix", registry.get("location", ""))
            if not isinstance(prefix, str) or "*" in prefix:
                raise ValueError("Ambiguous registry prefix")
            if not prefix or "docker.io/moby/buildkit" == prefix or "docker.io/moby/buildkit".startswith(prefix.rstrip("/") + "/"):
                if registry.get("location", prefix) != prefix or registry.get("mirror", []) or registry.get("insecure", False) is not False or registry.get("blocked", False) is not False:
                    raise BuildError("Cannot acquire the pinned builder: native registry policy remaps, mirrors or changes trust for its source. No pull was requested; this lane requires the original verified source without host-policy rewrites.")


class NativeBuild:
    """Execute the recorded rootless precedent on one frozen operation envelope."""

    def __init__(self, root, plan, role):
        self.root, self.plan = root, plan
        self.key = cache_key(Path(plan["checkout"]), plan["engine_id"])
        self.cache_directory = root.parent / ("cache." + self.key)
        self.volume = "magnet-image-build-" + self.key
        self.name = "magnet-image-build-" + plan["token"]
        self.logs = root / (role + "." + secrets.token_hex(8))
        self.logs.mkdir(mode=0o700)
        self.sequence = 0
        self.proxy = None
        self.proxy_values = {}

    def command(self, argv, operation, *, docker=False, capture=True, timeout=30):
        self.sequence += 1
        environment = operation_environment(self.root, self.plan) if docker else native_environment(self.plan)
        environment.update(self.proxy_values)
        return run_native(argv, environment=environment, directory=self.root,
            log=self.logs / f"{self.sequence:03d}.log", operation=operation, timeout_seconds=timeout, capture_output=capture)

    def docker(self, *argv, capture=True, timeout=30):
        return self.command([self.plan["docker_binary"], *argv], "Docker " + argv[0], docker=True, capture=capture, timeout=timeout)

    def check_engine(self):
        if json.loads(self.docker("info", "--format", "{{json .ID}}")) != self.plan["engine_id"]:
            raise BuildError("Cannot continue the selected build: the Docker engine identity changed. No further daemon request is authorized; retain the operation files.")

    def start_proxy(self):
        ready = self.logs / "proxy.port"
        log = open(self.logs / "proxy.log", "xb")
        try:
            self.proxy = subprocess.Popen([self.plan["python_binary"], "-I", "-B", str(self.root / "proxy.py"),
                "--interface", self.plan["interface"], "--ready-file", str(ready)],
                env=native_environment(self.plan), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024 ** 2, 8 * 1024 ** 2)))
        finally:
            log.close()
        deadline = time.monotonic() + 10
        while not ready.exists():
            if time.monotonic() >= deadline or os.waitid(os.P_PID, self.proxy.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                raise BuildError("Cannot start the interface-bound build proxy: it did not become ready. No builder was requested; retain the private operation diagnostics.")
            time.sleep(0.05)
        with open(ready, "r", encoding="ascii") as stream:
            receipt = stream.read(7)
        if re.fullmatch(r"[0-9]{1,5}\n", receipt) is None or not 0 < int(receipt) < 65536:
            raise BuildError("Cannot use the build proxy: its readiness receipt is invalid. No builder was requested.")
        port = receipt[:-1]
        url = "http://127.0.0.1:" + port
        self.proxy_values = {"HTTP_PROXY": url, "HTTPS_PROXY": url, "http_proxy": url, "https_proxy": url,
                             "NO_PROXY": "", "no_proxy": "", "ALL_PROXY": "", "all_proxy": ""}

    def close_proxy(self):
        if self.proxy is not None:
            retire_client(self.proxy, grace_seconds=5)
            self.proxy = None

    def acquire_builder(self):
        """Verify the original pinned image through native tooling and import it.

        Image acquisition and archive handoff precede any builder-container
        request. Empty auth/certificate inputs prevent credential inheritance.
        """
        anonymous_registry_policy(self.plan["home"])
        podman = self.plan["podman_binary"]
        cached = self.command([podman, "--remote=false", "images", "--quiet", BUILDER_IMAGE], "builder cache lookup")
        if not cached.strip():
            self.command([podman, "--remote=false", "pull", "--quiet", "--platform", PLATFORM, "--tls-verify=true",
                "--authfile", str(self.root / "auth.json"), "--cert-dir", str(self.root / "certs"), BUILDER_IMAGE], "builder acquisition", timeout=600)
        image = json.loads(self.command([podman, "--remote=false", "image", "inspect", BUILDER_IMAGE], "builder image admission"))
        if not isinstance(image, list) or len(image) != 1:
            raise BuildError("Cannot admit the pinned builder: native image inspection did not report one image. No builder was requested.")
        image = image[0]
        if not isinstance(image, dict) or not isinstance(image.get("Config"), dict):
            raise BuildError("Cannot admit the pinned builder: native image configuration is invalid. No builder was requested.")
        identifier = image.get("Id")
        if not BuilderCache._valid_cid(identifier) or image.get("Os") != "linux" or image.get("Architecture") != "amd64" or \
                image.get("Config", {}).get("User") != "1000:1000":
            raise BuildError("Cannot admit the pinned builder: its identity, platform or rootless user does not match. No builder was requested.")
        image_id = "sha256:" + identifier
        archive = self.root / "builder.tar"
        self.command([podman, "--remote=false", "save", "--format", "docker-archive", "--output", str(archive), image_id], "builder archive", capture=False, timeout=120)
        self.docker("load", "--input", str(archive), capture=False, timeout=120)
        imported = json.loads(self.docker("image", "inspect", image_id))
        if not isinstance(imported, list) or len(imported) != 1 or not isinstance(imported[0], dict) or not isinstance(imported[0].get("Config"), dict) or \
                imported[0].get("Id") != image_id or imported[0].get("Os") != "linux" or imported[0].get("Architecture") != "amd64" or \
                imported[0]["Config"].get("User") != "1000:1000" or imported[0].get("Config", {}).get("Entrypoint") != ["rootlesskit", "buildkitd"] or \
                imported[0].get("Config", {}).get("Volumes") != {"/home/user/.local/share/buildkit": {}}:
            raise BuildError("Cannot admit the builder archive handoff: Docker did not retain its expected configuration identity and entrypoint. No builder was requested.")
        archive.unlink()
        return image_id

    def labels(self):
        return {"io.magnet.image-build.cache": self.key, "io.magnet.image-build.owner": str(os.getuid()), "io.magnet.image-build.builder": BUILDER_IMAGE}

    def prepare_volume(self):
        args = ["volume", "create", "--driver", "local"]
        for key, value in self.labels().items():
            args += ["--label", key + "=" + value]
        self.docker(*args, self.volume)
        records = json.loads(self.docker("volume", "inspect", self.volume))
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict) or records[0].get("Name") != self.volume or records[0].get("Driver") != "local" or \
                records[0].get("Labels") != self.labels() or records[0].get("Options") not in (None, {}):
            raise BuildError("Cannot use the named builder cache: its native volume metadata does not establish this lane's ownership. No builder was requested; the volume was not removed.")

    def create_arguments(self, image_id):
        """Apply the recorded rootless grants without disabling the RUN sandbox.

        Named AppArmor and seccomp/system-path exceptions support rootless
        unshare/mount operations; none establishes hostile-code confinement.
        The GC tuple is a reclaim target, not a volume quota.
        """
        args = ["create", "--name", self.name, "--pull=never", "--network=host", "--user=1000:1000", "--read-only", "--runtime=runc", "--cgroupns=private",
            "--security-opt", "seccomp=unconfined", "--security-opt", "apparmor=" + self.plan["apparmor_profile"],
            "--security-opt", "systempaths=unconfined", "--cpus=2", "--memory=8g", "--memory-swap=8g", "--pids-limit=512",
            "--log-driver=json-file", "--log-opt", "max-size=4m", "--log-opt", "max-file=1",
            "--mount", "type=volume,source=" + self.volume + ",target=/home/user/.local/share/buildkit",
            "--tmpfs", "/home/user/.local/tmp:rw,exec,size=64m,uid=1000,gid=1000",
            "--tmpfs", "/run/user/1000:rw,exec,size=16m,uid=1000,gid=1000", "--tmpfs", "/tmp:rw,noexec,size=16m"]
        for key, value in {**self.labels(), "io.magnet.image-build.operation": self.plan["token"]}.items():
            args += ["--label", key + "=" + value]
        for key, value in self.proxy_values.items():
            args += ["--env", key + "=" + value]
        return args + [image_id, "--addr", "unix:///run/user/1000/buildkit/buildkitd.sock", "--root", "/home/user/.local/share/buildkit",
            "--oci-worker-snapshotter=native", "--oci-worker-rootless=true", "--oci-worker-no-process-sandbox=false",
            "--containerd-worker=false", "--oci-worker-gc-keepstorage=0,102400,32768"]

    def admit_container(self, reference, image_id):
        records = json.loads(self.docker("container", "inspect", reference))
        if not isinstance(records, list) or len(records) != 1 or not isinstance(records[0], dict):
            raise BuildError("Cannot admit the builder container: native inspection did not report one container. No start or removal is authorized.")
        value = records[0]
        config, host = value.get("Config", {}), value.get("HostConfig", {})
        if not isinstance(config, dict) or not isinstance(host, dict):
            raise BuildError("Cannot admit the builder container: native configuration fields are invalid. No start or removal is authorized.")
        expected = {"Privileged": False, "ReadonlyRootfs": True, "NetworkMode": "host", "Memory": 8 * 1024 ** 3,
                    "MemorySwap": 8 * 1024 ** 3, "NanoCpus": 2000000000, "PidsLimit": 512, "Runtime": "runc", "CgroupnsMode": "private"}
        labels = {**self.labels(), "io.magnet.image-build.operation": self.plan["token"]}
        if not BuilderCache._valid_cid(value.get("Id")) or value.get("Name") != "/" + self.name or value.get("Image") != image_id or \
                value.get("AppArmorProfile") != self.plan["apparmor_profile"] or config.get("User") != "1000:1000" or \
                not isinstance(config.get("Labels"), dict) or any(config["Labels"].get(key) != item for key, item in labels.items()) or \
                any(host.get(key) != expected_value or type(host.get(key)) is not type(expected_value) for key, expected_value in expected.items()):
            raise BuildError("Cannot admit builder ownership and posture: native container metadata does not match this operation. No start or removal is authorized; retain the cache fence.")
        mounts = value.get("Mounts", [])
        if not isinstance(mounts, list) or any(not isinstance(mount, dict) for mount in mounts):
            raise BuildError("Cannot admit builder mounts: native mount records are invalid. No start or removal is authorized; retain the cache fence.")
        volumes = [mount for mount in mounts if mount.get("Type") == "volume"]
        # Docker CLI consumes systempaths=unconfined rather than storing it in
        # SecurityOpt; admit its actual empty mask/read-only path grants.
        # https://github.com/docker/cli/blob/v29.6.1/cli/command/container/opts.go#L911-L926
        security = {"seccomp=unconfined", "apparmor=" + self.plan["apparmor_profile"]}
        tmpfs = {"/home/user/.local/tmp": "rw,exec,size=64m,uid=1000,gid=1000", "/run/user/1000": "rw,exec,size=16m,uid=1000,gid=1000", "/tmp": "rw,noexec,size=16m"}
        if len(volumes) != 1 or volumes[0].get("Name") != self.volume or volumes[0].get("Destination") != "/home/user/.local/share/buildkit" or \
                any(mount.get("Type") not in {"volume", "tmpfs"} for mount in mounts) or host.get("PublishAllPorts") is not False or \
                any(host.get(key) not in (None, []) for key in ("Binds", "Devices", "DeviceRequests", "CapAdd", "ExtraHosts", "VolumesFrom")) or \
                host.get("PortBindings") not in (None, {}) or not isinstance(host.get("SecurityOpt"), list) or \
                any(not isinstance(option, str) for option in host["SecurityOpt"]) or set(host["SecurityOpt"]) != security or \
                host.get("MaskedPaths") != [] or host.get("ReadonlyPaths") != [] or host.get("Tmpfs") != tmpfs:
            raise BuildError("Cannot admit builder mounts: its storage or port grants differ from this operation. No start or removal is authorized; retain the cache fence.")
        return value["Id"]

    def require_worker(self, cid):
        workers = json.loads(self.docker("exec", cid, "buildctl", "debug", "workers", "--format", "{{json .}}"))
        if not isinstance(workers, list) or len(workers) != 1 or not isinstance(workers[0], dict) or not isinstance(workers[0].get("labels"), dict) or \
                workers[0].get("labels", {}).get("org.mobyproject.buildkit.worker.oci.process-mode") != "sandbox" or \
                workers[0].get("labels", {}).get("org.mobyproject.buildkit.worker.snapshotter") != "native":
            raise BuildError("Cannot use the rootless builder: its worker did not establish sandbox process mode and native snapshotting. No image build was requested.")
        maps = self.docker("exec", cid, "sh", "-ec", 'test "$(stat -c %u:%g /home/user/.local/share/buildkit)" = 1000:1000; '
            'set -- $(pidof buildkitd); test "$#" = 1; cat /proc/$1/uid_map /proc/$1/gid_map')
        if [line.split() for line in maps.decode("ascii").splitlines()] != [["0", "1000", "1"], ["1", "100000", "65536"]] * 2:
            raise BuildError("Cannot use the builder: its daemon UID/GID maps do not establish the recorded rootless namespace. No image build was requested.")

    def build(self, cid):
        """Export an archive and record its ID only after Docker confirms that ID.

        Remote Buildx attaches by exact container ID using ordinary Docker
        exec; it must not bootstrap its privileged docker-container driver.
        The deployment caller still owns final tag/contract/provenance admission.
        """
        builder = self.name
        self.docker("buildx", "create", "--name", builder, "--driver", "remote", "docker-container://" + cid)
        self.docker("buildx", "inspect", "--bootstrap", builder, timeout=120)
        self.require_worker(cid)
        args = ["buildx", "build", "--builder", builder, "--progress=plain", *self.plan["build_argv"][:-1]]
        for key, value in self.proxy_values.items():
            args += ["--build-arg", key + "=" + value]
        args += ["--output", "type=docker,dest=" + str(self.root / "image.tar"), "--metadata-file", str(self.root / "export.json"), self.plan["build_argv"][-1]]
        self.docker(*args, capture=False, timeout=self.plan["timeout_seconds"])
        with open(self.root / "export.json", "rb") as stream:
            raw = stream.read(MAX_COMMAND_RESULT_BYTES + 1)
        if len(raw) > MAX_COMMAND_RESULT_BYTES:
            raise BuildError("Cannot admit the image export: BuildKit metadata exceeds 1048576 bytes. No image success was reported; retain the operation files.")
        metadata = json.loads(raw, object_pairs_hook=unique_json_fields)
        identifier = metadata.get("containerimage.config.digest") if isinstance(metadata, dict) else None
        if not is_digest(identifier):
            raise BuildError("Cannot admit the image export: BuildKit did not report its immutable configuration digest. The local build cache may exist; no image success was reported.")
        self.docker("load", "--input", str(self.root / "image.tar"), capture=False, timeout=300)
        loaded = json.loads(self.docker("image", "inspect", identifier))
        if not isinstance(loaded, list) or len(loaded) != 1 or not isinstance(loaded[0], dict) or loaded[0].get("Id") != identifier:
            raise BuildError("Cannot admit the image archive handoff: Docker's loaded identity differs from the exporter configuration digest. No image success was reported.")
        write_new_record(self.root / "result.json", {"operation": self.plan["token"], "image_id": identifier})


def run_worker(root, plan):
    """Hold the reserved cache lease through work and proxy-retirement attempt.

    Persist container-create intent before requesting a builder container, then retain its exact
    admitted ID for service cleanup. Failure never means daemon cancellation.
    """
    build = NativeBuild(root, plan, "worker")
    with BuilderCache(build.cache_directory, plan["token"]) as cache:
        if cache.read() != {"operation": plan["token"], "mutation": "reserved"}:
            raise BuildError("Cannot start the build worker: this operation has no matching reservation. No new builder was requested.")
        require_capture(plan)
        build.check_engine()
        primary = None
        try:
            build.start_proxy()
            image_id = build.acquire_builder()
            build.prepare_volume()
            cache.begin(image_id)
            cid = build.docker(*build.create_arguments(image_id)).decode().strip()
            cache.acknowledge_creation(cid)
            build.admit_container(cid, image_id)
            build.docker("start", cid)
            build.build(cid)
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                build.close_proxy()
            except BaseException as cleanup:
                if primary is not None:
                    raise BaseExceptionGroup("Build worker and proxy retirement failed", [primary, cleanup]) from None
                raise


def cleanup_worker(root, plan):
    """Retire only this journal's positively owned builder and record completion.

    A reserved/no-builder operation stays fenced until its launcher joins the
    owning service. An unknown create cannot be cleared from an absent name.
    The persistent cache volume is retained, never removed here.
    """
    build = NativeBuild(root, plan, "cleanup")
    build.check_engine()
    with BuilderCache(build.cache_directory, plan["token"]) as cache:
        value = cache.read()
        if value is None:
            receipt = require_retirement_receipt(root, plan["token"])
            if receipt.get("container_id") and build.docker("container", "ls", "--all", "--quiet", "--no-trunc", "--filter", "id=" + receipt["container_id"]).strip():
                raise BuildError("Cannot confirm the recorded builder retirement: its exact container is present again. Retain the operation evidence.")
        if value is not None and (value["mutation"] == "create" or value.get("container_id")):
            image_id = value["image_id"]
            cid = value.get("container_id")
            if cid is None:
                # Positive typed ownership can recover a lost create receipt;
                # an absent name cannot establish cancellation of that create.
                cid = build.admit_container(build.name, image_id)
                cache.acknowledge_creation(cid)
            if value["mutation"] == "create":
                cache.begin_removal(cid)
            present = build.docker("container", "ls", "--all", "--quiet", "--no-trunc", "--filter", "id=" + cid).decode().strip()
            if present:
                if value["mutation"] == "retired":
                    raise BuildError("Cannot confirm the recorded builder retirement: its exact container is present again. Retain the operation and cache fence.")
                if present != cid or build.admit_container(cid, image_id) != cid:
                    raise BuildError("Cannot retire the builder: the admitted engine reported conflicting container identity. Retain the operation files and cache fence.")
                build.docker("rm", "--force", cid, timeout=60)
                if build.docker("container", "ls", "--all", "--quiet", "--no-trunc", "--filter", "id=" + cid).strip():
                    raise BuildError("Cannot confirm builder retirement: its exact container remains on the admitted engine. Retain the operation files and cache fence.")
            cache.finish_removal(cid, root / "retired.json", image_id=image_id)
        complete = root / "cleanup-complete.json"
        if complete.exists():
            if read_private_record(complete, sync=True) != {"operation": plan["token"]}:
                raise BuildError("Cannot admit the completed cleanup handler: its existing receipt belongs to another operation. Retain the operation evidence.")
            fsync_parent(complete)
        else:
            write_new_record(complete, {"operation": plan["token"]})


def prepare_operation(checkout, capture, interface, deadline, argv):
    """Freeze private operation files without launching or taking capture ownership.

    The caller owns capture disposal until it admits the returned directory and
    transfers ownership immediately before launch. Failed preparation removes
    only its own partial operation, never the caller's capture.
    """
    checkout, capture = checkout.resolve(strict=True), capture.resolve(strict=True)
    home = pwd.getpwuid(os.getuid()).pw_dir
    if os.getuid() == 0 or os.getgid() == 0 or deadline not in {"10m", "6h"} or not argv or argv[-1] == "":
        raise BuildError("Cannot prepare the selected build: a non-root operator, supported deadline and captured build arguments are required. No build was started.")
    if capture == Path(home) or capture == checkout or capture in checkout.parents or len(capture.parts) < 3:
        raise BuildError("Cannot prepare the selected build: the captured-input path is too broad or overlaps the checkout. No capture deletion or build is authorized.")
    info = capture.stat(follow_symlinks=False)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", interface) is None:
        raise BuildError("Cannot prepare the selected build: its interface name is invalid. No build was started.")
    try:
        socket.if_nametoindex(interface)
    except OSError:
        raise BuildError("Cannot prepare the selected build: its requested network interface is unavailable. No build was started.") from None
    profile = read_host_policy(checkout / "state/image-build.toml")
    state = checkout / "state/image-builds"
    if (checkout / "state").exists() and (checkout / "state").resolve() != checkout / "state":
        raise BuildError("Cannot prepare the selected build: its state directory is redirected outside the checkout. No build was started.")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        require_private_fd(fd, directory=True)
    finally:
        os.close(fd)
    token = secrets.token_hex(16)
    root = state / ("operation." + token)
    root.mkdir(mode=0o700)
    owned_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        plan = {"token": token, "checkout": str(checkout), "capture": str(capture), "capture_device": info.st_dev,
            "capture_inode": info.st_ino, "interface": interface, "apparmor_profile": profile, "docker_host": "unix:///var/run/docker.sock",
            "home": home, "build_argv": argv, "timeout_seconds": 600 if deadline == "10m" else 21600}
        populate_operation(root, plan)
        return root
    except BaseException:
        try:
            owned, present = os.fstat(owned_fd), root.stat(follow_symlinks=False)
            if (owned.st_dev, owned.st_ino) != (present.st_dev, present.st_ino):
                raise OSError("The partial operation was replaced")
            shutil.rmtree(root)
        except OSError:
            raise BuildError(f"Cannot finish preparation or remove its partial operation: {root}. No build service was launched; the caller still owns captured-input cleanup.") from None
        raise
    finally:
        os.close(owned_fd)


def populate_operation(root, plan):
    """Freeze consumers without launching a builder; the caller owns handoff."""
    for name in ("bin", "caller-bin", "docker", "buildx", "certs"):
        (root / name).mkdir(mode=0o700)
    binaries = {}
    for name in ("docker", "podman"):
        executable = shutil.which(name)
        if executable is None:
            raise BuildError(f"Cannot prepare the selected build: {name} is not installed on the host PATH. No build service was launched.")
        binaries[name + "_binary"] = str(Path(executable).resolve(strict=True))
    binaries["python_binary"] = str(Path(sys.executable).resolve(strict=True))
    (root / "bin/docker").symlink_to(binaries["docker_binary"])
    write_new_record(root / "docker/config.json", {"auths": {}})
    write_new_record(root / "auth.json", {"auths": {}})
    plan.update(binaries)
    require_capture(plan)
    proxy_source = Path(plan["checkout"]) / "scripts/image-build-proxy.py"
    shutil.copyfile(proxy_source, root / "proxy.py")
    (root / "proxy.py").chmod(0o400)
    source = Path(__file__).read_bytes().split(b"\n", 1)[1]
    (root / "helper.py").write_bytes(("#!" + binaries["python_binary"] + " -I\n").encode() + source)
    (root / "helper.py").chmod(0o500)
    (root / "caller-bin/docker").symlink_to(root / "helper.py")
    bootstrap = NativeBuild(root, {**plan, "engine_id": "preparation"}, "prepare")
    engine_id = json.loads(bootstrap.docker("info", "--format", "{{json .ID}}"))
    if not isinstance(engine_id, str) or not engine_id or len(engine_id) > 256:
        raise BuildError("Cannot prepare the selected build: Docker did not report an engine identity. No build was started.")
    plan["engine_id"] = engine_id
    write_new_record(root / "plan.json", plan)


def unit_commands(root, plan):
    start = [plan["python_binary"], "-I", "-B", str(root / "helper.py"), "worker", str(root)]
    stop = [plan["python_binary"], "-I", "-B", str(root / "helper.py"), "cleanup", str(root)]
    return start, stop


def manager_property(build, object_path, interface, name):
    message = json.loads(build.command(["/usr/bin/busctl", "--user", "--json=short", "get-property",
        "org.freedesktop.systemd1", object_path, interface, name], "service ownership query"), object_pairs_hook=unique_json_fields)
    signatures = {"MainPID": "u", "ExecMainExitTimestampMonotonic": "t", "ExecMainCode": "i", "ExecMainStatus": "i", "ControlGroup": "s", "ActiveState": "s"}
    expected = str if signatures[name] == "s" else int
    if not isinstance(message, dict) or set(message) != {"type", "data"} or message["type"] != signatures[name] or type(message["data"]) is not expected:
        raise BuildError("Cannot admit build-service state: its native property signature or value type is invalid. Retain the operation files; no terminal success was confirmed.")
    return message["data"]


def admit_unit(build, unit):
    message = json.loads(build.command(["/usr/bin/busctl", "--user", "--json=short", "call", "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "GetUnit", "s", unit], "service ownership query"), object_pairs_hook=unique_json_fields)
    if not isinstance(message, dict) or set(message) != {"type", "data"} or message.get("type") != "o" or not isinstance(message.get("data"), list) or \
            len(message["data"]) != 1 or not isinstance(message["data"][0], str) or re.fullmatch(r"(?:/[A-Za-z0-9_]+)+", message["data"][0]) is None:
        raise BuildError("Cannot confirm the build service: its native unit identity is invalid. No stop was requested; retain the operation files.")
    path = message["data"][0]
    start, stop = unit_commands(build.root, build.plan)
    commands = []
    for name in ("ExecStart", "ExecStopPost"):
        raw = build.command(["/usr/bin/busctl", "--user", "--json=short", "get-property", "org.freedesktop.systemd1",
            path, "org.freedesktop.systemd1.Service", name], "service ownership query")
        commands.append(decode_unit_command(raw))
    require_unit_owner(observed_start=commands[0], observed_stop=commands[1], expected_start=start, expected_stop=stop)
    return path


def systemd_command(argv):
    # ':' disables variable expansion; '%' still needs specifier escaping.
    # systemd.service(5), Command Lines / ':' executable prefix.
    return ":" + " ".join(json.dumps(arg.replace("%", "%%"), ensure_ascii=False) for arg in argv)


def launch_operation(root, plan):
    """Run the frozen worker under a bounded service and join it before returning ID.

    Exact native manager argv confers stop authority. Unknown launch or failed
    retirement retains the capture and cache fence; a killed client is not
    evidence that daemon effects were canceled.
    """
    build = NativeBuild(root, plan, "launch")
    require_capture(plan)
    build.check_engine()
    unit = build.name + ".service"
    start, stop = unit_commands(root, plan)
    with BuilderCache(build.cache_directory, plan["token"]) as cache:
        cache.reserve()
    args = ["/usr/bin/systemd-run", "--user", "--unit=" + unit, "--expand-environment=no", "--service-type=exec",
        "--property=RemainAfterExit=yes", "--property=KillMode=control-group", "--property=TimeoutStopSec=180",
        "--property=RuntimeMaxSec=" + str(plan["timeout_seconds"]), "--property=CPUQuota=100%", "--property=MemoryMax=2G",
        "--property=MemorySwapMax=0", "--property=TasksMax=128", "--property=ExecStopPost=" + systemd_command(stop), *start]
    completed = False
    cgroup = None
    primary = None
    try:
        build.command(args, "service launch")
        deadline = time.monotonic() + plan["timeout_seconds"]
        while time.monotonic() < deadline:
            path = admit_unit(build, unit)
            observed_group = manager_property(build, path, "org.freedesktop.systemd1.Service", "ControlGroup")
            if observed_group:
                cgroup = observed_group
            main = manager_property(build, path, "org.freedesktop.systemd1.Service", "MainPID")
            exited = manager_property(build, path, "org.freedesktop.systemd1.Service", "ExecMainExitTimestampMonotonic")
            code = manager_property(build, path, "org.freedesktop.systemd1.Service", "ExecMainCode")
            status = manager_property(build, path, "org.freedesktop.systemd1.Service", "ExecMainStatus")
            if main == 0 and exited > 0:
                completed = code == os.CLD_EXITED and status == 0
                if not completed:
                    raise BuildError(f"The selected image build did not complete successfully: worker termination code={code}, status={status}. No image success was reported; retain the operation diagnostics.")
                break
            time.sleep(0.5)
        if not completed:
            raise BuildError("Cannot confirm selected image-build completion within its deadline. Daemon work may have started; no image success or cancellation was confirmed.")
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            retire_service(build, unit, cgroup)
        except BaseException as cleanup:
            if primary is not None:
                raise BaseExceptionGroup("Build launch and service retirement failed", [primary, cleanup]) from None
            raise
    result = read_private_record(root / "result.json")
    if not isinstance(result, dict) or set(result) != {"operation", "image_id"} or result["operation"] != plan["token"] or not is_digest(result["image_id"]):
        raise BuildError("Cannot admit the selected image build: its completed result receipt is invalid. No image success was reported.")
    return result["image_id"]


def retire_service(build, unit, cgroup):
    """Join the exact owned service, confirm cleanup, then publish its joined receipt."""
    root, plan = build.root, build.plan
    try:
        path = admit_unit(build, unit)
        current_group = manager_property(build, path, "org.freedesktop.systemd1.Service", "ControlGroup")
        cgroup = current_group or cgroup
        retirement = "stop_joined"
        if cgroup:
            if not cgroup.startswith("/user.slice/") or not cgroup.endswith("/" + unit) or any(part in {".", ".."} for part in cgroup.split("/")):
                raise BuildError("Cannot retire the build service: its admitted cgroup identity is invalid. Retain the operation files and capture.")
        else:
            retirement, cgroup = "already_retired", ""
            state = manager_property(build, path, "org.freedesktop.systemd1.Unit", "ActiveState")
            main = manager_property(build, path, "org.freedesktop.systemd1.Service", "MainPID")
            exited = manager_property(build, path, "org.freedesktop.systemd1.Service", "ExecMainExitTimestampMonotonic")
            if state not in {"failed", "inactive"} or main != 0 or exited <= 0 or read_private_record(root / "cleanup-complete.json") != {"operation": plan["token"]}:
                raise BuildError("Cannot confirm the empty build-service cgroup: this owned unit has no complete terminal/cleanup evidence. Retain the reservation and capture.")
        build.command(["/usr/bin/systemctl", "--user", "stop", unit], "service retirement", timeout=190)
        events = Path("/sys/fs/cgroup" + cgroup) / "cgroup.events"
        if cgroup and events.exists() and "populated 0" not in events.read_text().splitlines():
            raise BuildError("Cannot confirm build-service retirement: its admitted cgroup still has processes. Retain the operation files and capture.")
        if read_private_record(root / "cleanup-complete.json") != {"operation": plan["token"]}:
            raise BuildError("Cannot confirm build cleanup: its completed handler receipt is missing or invalid. Retain the operation files and capture.")
        with BuilderCache(build.cache_directory, plan["token"]) as cache:
            value = cache.read()
            if value is not None and value.get("mutation") == "reserved":
                cache.finish_reservation(root / "retired.json")
            elif value is not None:
                raise BuildError("Cannot confirm build retirement: the cleanup handler left an unresolved cache fence. Retain the operation and captured inputs.")
            require_retirement_receipt(root, plan["token"])
        require_capture(plan)
        write_new_record(root / "joined.json", {"operation": plan["token"], "unit": unit, "retirement": retirement, "cgroup": cgroup})
    except (OSError, ValueError) as error:
        raise BuildError("Cannot confirm build-service retirement: its native state or durable cleanup evidence could not be admitted. Retain the operation and capture; no retirement was confirmed.") from error


def require_retirement_receipt(root, token):
    """Admit the durable outcome shared by cleanup, join and capture disposal."""
    retired = read_private_record(root / "retired.json")
    no_builder = {"operation": token, "mutation": "retired", "outcome": "no_builder"}
    builder_retired = isinstance(retired, dict) and set(retired) == {"operation", "mutation", "image_id", "container_id"} and \
        retired["operation"] == token and retired["mutation"] == "retired" and is_digest(retired["image_id"]) and BuilderCache._valid_cid(retired["container_id"])
    if not (retired == no_builder or builder_retired):
        raise BuildError("Cannot confirm build retirement: its durable receipt is invalid or belongs to another operation. Retain the operation and captured inputs.")
    return retired


def reconcile_operation(root, plan):
    """Retire a failed reservation through its frozen unit without rerunning work.

    The current helper supplies corrected orchestration; native argv must still
    name the operation's original frozen helper. Only positive existing-unit
    terminal evidence authorizes this reservation-only recovery.
    """
    require_capture(plan)
    build = NativeBuild(root, plan, "reconcile")
    build.check_engine()
    with BuilderCache(build.cache_directory, plan["token"]) as cache:
        if cache.read() != {"operation": plan["token"], "mutation": "reserved"}:
            raise BuildError("Cannot reconcile the selected build reservation: its matching reserved journal state is absent. No service stop or cache mutation was requested; retain the operation evidence.")
    unit = build.name + ".service"
    path = admit_unit(build, unit)
    if manager_property(build, path, "org.freedesktop.systemd1.Unit", "ActiveState") not in {"failed", "inactive"} or \
            manager_property(build, path, "org.freedesktop.systemd1.Service", "MainPID") != 0 or \
            manager_property(build, path, "org.freedesktop.systemd1.Service", "ExecMainExitTimestampMonotonic") <= 0:
        raise BuildError("Cannot reconcile the build reservation: its exact owned service has not completed. No stop or cache mutation was requested; retain the operation evidence.")
    retire_service(build, unit, None)


def finish_operation(root, plan):
    """Dispose proof-gated captures after the caller's final image admission.

    This helper checks retirement/deletion authority, not image provenance.
    Capture replacement never confers deletion authority over the new path.
    Delete the capture before operation files; report each disposal phase if it
    fails, without claiming that already-removed inputs remain.
    """
    require_operation_root(root, plan)
    joined = read_private_record(root / "joined.json")
    unit = "magnet-image-build-" + plan["token"] + ".service"
    require_retirement_receipt(root, plan["token"])
    if not isinstance(joined, dict) or set(joined) != {"operation", "unit", "retirement", "cgroup"} or \
            joined["operation"] != plan["token"] or joined["unit"] != unit or \
            not ((joined["retirement"] == "already_retired" and joined["cgroup"] == "") or \
                 (joined["retirement"] == "stop_joined" and isinstance(joined["cgroup"], str) and joined["cgroup"].startswith("/user.slice/") and joined["cgroup"].endswith("/" + unit))) or \
            read_private_record(root / "cleanup-complete.json") != {"operation": plan["token"]}:
        raise BuildError("Cannot remove the build operation files: completed retirement evidence is missing. Retain the operation and captured inputs.")
    capture = require_capture(plan)
    try:
        shutil.rmtree(capture)
    except OSError:
        raise BuildError(f"The image and resource retirement were verified, but captured-input removal did not complete: {capture}. Private operation evidence remains at {root}; no rebuild is required.") from None
    try:
        shutil.rmtree(root)
    except OSError:
        raise BuildError(f"The image and resource retirement were verified and captured inputs were removed, but operation-file cleanup did not complete: {root}. No rebuild is required.") from None


def main():
    if Path(sys.argv[0]).name == "docker":
        root = Path(__file__).resolve().parent
        plan = load_plan(root)
        os.execve(plan["docker_binary"], [plan["docker_binary"], *sys.argv[1:]], operation_environment(root, plan))
    parser = argparse.ArgumentParser(description="Own one interface-selected image-build operation.")
    commands = parser.add_subparsers(dest="action", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("--checkout", type=Path, required=True)
    prepare.add_argument("--capture", type=Path, required=True)
    prepare.add_argument("--interface", required=True)
    prepare.add_argument("--deadline", required=True)
    prepare.add_argument("build_argv", nargs=argparse.REMAINDER)
    for action in ("launch", "worker", "cleanup", "finish", "reconcile"):
        commands.add_parser(action).add_argument("root", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        argv = args.build_argv[1:] if args.build_argv[:1] == ["--"] else args.build_argv
        print(prepare_operation(args.checkout, args.capture, args.interface, args.deadline, argv))
    else:
        root = args.root.absolute()
        plan = load_plan(root)
        if args.action == "launch":
            print(launch_operation(root, plan))
        elif args.action == "worker":
            run_worker(root, plan)
        elif args.action == "cleanup":
            cleanup_worker(root, plan)
        elif args.action == "reconcile":
            reconcile_operation(root, plan)
        else:
            finish_operation(root, plan)


def report_failure(error):
    """Project independent failures without exposing native payloads or causes."""
    if isinstance(error, BaseExceptionGroup):
        print("The selected build has multiple failures; operation and cleanup outcomes follow separately.", file=sys.stderr)
        status = 2
        for child in error.exceptions:
            child_status = report_failure(child)
            if child_status == 130 or (status == 2 and child_status != 2):
                status = child_status
        return status
    if isinstance(error, KeyboardInterrupt):
        print("The selected build was interrupted. Retained operation evidence determines whether resource retirement completed.", file=sys.stderr)
        return 130
    if isinstance(error, SystemExit):
        print("The selected build client exited during its operation or cleanup. Retain the operation evidence.", file=sys.stderr)
        return error.code if type(error.code) is int and error.code != 0 else 2
    message = str(error) if isinstance(error, BuildError) else "Cannot complete the selected image-build operation: its native evidence or owned files could not be admitted. Retain the operation and capture; no image success was reported."
    print(message, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        main()
    except (BuildError, OSError, ValueError, BaseExceptionGroup) as error:
        raise SystemExit(report_failure(error))
