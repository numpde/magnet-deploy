#!/usr/bin/env python3
"""Copy lock-selected wheel candidates into an unpublished build context.

Offline pip owns dependency, platform and hash admission. This host helper only
limits the cache grant and binds the separately released core to its pin.
"""

import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tomllib


class WheelStagingRefused(ValueError):
    pass


def verify_release(context: Path, *, native: bool = False):
    release = json.loads((context / "provider-core-release.json").read_bytes())
    version = release["version"]
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", version):
        raise WheelStagingRefused("the core release version must be a three-part numeric version")
    core_lock = (context / "provider-core-install.lock").read_bytes()
    if hashlib.sha256(core_lock).hexdigest() != release["install_lock_sha256"]:
        raise WheelStagingRefused("the shared install lock does not match the release pin")
    if not native:
        project = tomllib.loads((context / "pyproject.toml").read_text())
        if f"provider-core=={version}" not in project["project"]["dependencies"]:
            raise WheelStagingRefused("the package dependency does not select the pinned core release")
    return release, core_lock


def stage(context: Path, wheelhouse: Path, *, native: bool = False) -> None:
    release, core_lock = verify_release(context, native=native)
    version = release["version"]
    if not wheelhouse.is_dir() or wheelhouse.is_symlink():
        raise WheelStagingRefused("the wheelhouse must be an explicitly selected regular directory")
    # Both inputs are reviewed generated locks. Read only their exact pin lines;
    # pip consumes their complete syntax and hashes during the offline build.
    locks = core_lock
    if not native:
        locks += b"\n" + (context / "requirements.lock").read_bytes()
    selected = {
        (name.lower().replace("-", "_").replace(".", "_"), version)
        for name, version in re.findall(
            r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", locks.decode(), re.MULTILINE,
        )
    }
    destination = context / ".wheelhouse"
    destination.mkdir(mode=0o700)
    for source in sorted(wheelhouse.glob("*.whl")):
        fields = source.name[:-4].split("-")
        if len(fields) not in (5, 6) or (fields[0].lower(), fields[1]) not in selected:
            continue
        if source.is_symlink() or not source.is_file():
            raise WheelStagingRefused("a selected wheel candidate is not a regular file")
        with source.open("rb") as reader, (destination / source.name).open("xb") as writer:
            shutil.copyfileobj(reader, writer)
    core = destination / f"provider_core-{version}-py3-none-any.whl"
    if not core.is_file():
        raise WheelStagingRefused("the pinned core wheel is absent from the selected wheelhouse")
    with core.open("rb") as reader:
        digest = hashlib.file_digest(reader, "sha256").hexdigest()
    if digest != release["wheel_sha256"]:
        raise WheelStagingRefused("the staged core wheel does not match the release pin")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "verify":
            print(verify_release(Path(sys.argv[2]))[0]["version"])
        elif len(sys.argv) == 4 and sys.argv[1] == "native":
            stage(Path(sys.argv[2]), Path(sys.argv[3]), native=True)
        elif len(sys.argv) == 3:
            stage(Path(sys.argv[1]), Path(sys.argv[2]))
        else:
            raise WheelStagingRefused("supply the captured build context and absolute wheelhouse directory")
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Native errors may contain arbitrary cache paths; keep those private.
        detail = str(error) if type(error) is WheelStagingRefused else "a required build input could not be read or copied"
        print(f"Cannot stage wheels: {detail}. No image build was started.", file=sys.stderr)
        sys.exit(2)
