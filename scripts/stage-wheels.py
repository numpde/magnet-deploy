#!/usr/bin/env python3
"""Copy lock-selected wheel candidates into an unpublished build context.

Offline pip owns dependency, platform and hash admission. This host helper only
limits the cache grant and binds the separately released core to its pin.
"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tomllib


class WheelStagingRefused(ValueError):
    pass



# Adapted from nmr-provider-tools d9e7b18, tools/wheelhouse.py::requirements
# and tools/artifacts.py::regular_file. Selection stays with the installer;
# this staging step freezes a restricted grant from captured lock inputs.
@contextmanager
def regular_file(path: Path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise WheelStagingRefused("a selected dependency artifact is not a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(descriptor)


def requirements(raw: bytes) -> dict[tuple[str, str], set[str]]:
    packages = {}
    current = None
    for raw_line in raw.splitlines():
        line = raw_line.decode().strip().removesuffix("\\").rstrip()
        if not line or line.startswith("#"):
            continue
        if match := re.fullmatch(r"--hash=sha256:([0-9a-f]{64})", line):
            if current is None:
                raise WheelStagingRefused("a captured dependency hash has no preceding package pin")
            packages[current].add(match[1])
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)", line)
        if match is None:
            raise WheelStagingRefused("captured dependency locks must contain only exact package pins and SHA-256 hashes")
        current = (re.sub(r"[-_.]+", "-", match[1]).lower(), match[2])
        if current in packages:
            raise WheelStagingRefused("a captured dependency lock repeats a package pin")
        packages[current] = set()
    if not packages or not all(packages.values()):
        raise WheelStagingRefused("every captured dependency pin must have SHA-256 hashes")
    return packages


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


def stage(
    context: Path, wheelhouse: Path, *, runner: str | None = None,
    target: str | None = None, provider_core_artifacts: Path | None = None,
) -> None:
    release, core_lock = verify_release(context, native=runner is not None)
    version = release["version"]
    if not wheelhouse.is_dir() or wheelhouse.is_symlink():
        raise WheelStagingRefused("the wheelhouse must be an explicitly selected regular directory")
    if provider_core_artifacts is not None and (
        not provider_core_artifacts.is_dir() or provider_core_artifacts.is_symlink()
    ):
        raise WheelStagingRefused("the selected provider-core artifact directory must be a regular directory")
    destination = context / ".wheelhouse"
    destination.mkdir(mode=0o700)
    selected = requirements(core_lock)
    if runner is None:
        selected.update(requirements((context / "requirements.lock").read_bytes()))
    else:
        directory = context / "models" / runner / "runner"
        selected.update(requirements((directory / "build-requirements.lock").read_bytes()))
        science = requirements((directory / "targets" / target / "requirements.lock").read_bytes())
        selected.update(science)
        for (name, pinned_version), hashes in science.items():
            if name != "antlr4-python3-runtime":
                continue
            archive = f"{name}-{pinned_version}.tar.gz"
            source = wheelhouse / archive
            if not source.exists():
                raise WheelStagingRefused("the locked Antlr source archive is absent from the selected wheelhouse")
            with regular_file(source) as reader, (destination / archive).open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            with (destination / archive).open("rb") as reader:
                if hashlib.file_digest(reader, "sha256").hexdigest() not in hashes:
                    raise WheelStagingRefused("the staged Antlr source archive does not match the captured target lock")
    for source in sorted(wheelhouse.glob("*.whl")):
        fields = source.name[:-4].split("-")
        if len(fields) not in (5, 6):
            continue
        key = re.sub(r"[-_.]+", "-", fields[0]).lower(), fields[1]
        if key not in selected:
            continue
        if provider_core_artifacts is not None and key[0] == "provider-core":
            continue
        with regular_file(source) as reader, (destination / source.name).open("xb") as writer:
            shutil.copyfileobj(reader, writer)
    core = destination / f"provider_core-{version}-py3-none-any.whl"
    if provider_core_artifacts is not None:
        issued = provider_core_artifacts / core.name
        if not issued.exists():
            raise WheelStagingRefused("the pinned core wheel is absent from the selected provider-core artifact directory")
        with regular_file(issued) as reader, core.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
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
        elif len(sys.argv) == 6 and sys.argv[1] == "native":
            stage(Path(sys.argv[2]), Path(sys.argv[3]), runner=sys.argv[4], target=sys.argv[5])
        elif len(sys.argv) == 8 and sys.argv[1] == "native" and sys.argv[6] == "--provider-core-artifacts":
            stage(
                Path(sys.argv[2]), Path(sys.argv[3]), runner=sys.argv[4], target=sys.argv[5],
                provider_core_artifacts=Path(sys.argv[7]),
            )
        elif len(sys.argv) == 3:
            stage(Path(sys.argv[1]), Path(sys.argv[2]))
        elif len(sys.argv) == 5 and sys.argv[3] == "--provider-core-artifacts":
            stage(
                Path(sys.argv[1]), Path(sys.argv[2]),
                provider_core_artifacts=Path(sys.argv[4]),
            )
        else:
            raise WheelStagingRefused("supply the captured build context and absolute wheelhouse directory")
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Native errors may contain arbitrary cache paths; keep those private.
        detail = str(error) if type(error) is WheelStagingRefused else "a required build input could not be read or copied"
        print(f"Cannot stage wheels: {detail}. No image build was started.", file=sys.stderr)
        sys.exit(2)
