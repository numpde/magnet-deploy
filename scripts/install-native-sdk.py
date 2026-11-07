#!/usr/bin/env python3
"""Install the released SDK closure without replacing scientific package pins.

Run inside the selected native image after its scientific lock is installed.
The captured wheel grant and pip enforce release bytes and dependency hashes.
"""

from importlib import metadata
from pathlib import Path
import re
import subprocess
import sys


def install(lock: Path, wheels: Path) -> None:
    pins = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", lock.read_text(), re.MULTILINE)
    for name, required in pins:
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
        if installed != required:
            raise SystemExit(
                f"Cannot install native SDK: the image has {name} {installed}; the released SDK requires {required}. "
                "Regenerate the runner target lock with dependencies/provider-core-native.lock before building."
            )
    subprocess.run([
        sys.executable, "-m", "pip", "install", "--ignore-installed", "--no-cache-dir", "--no-index",
        f"--find-links={wheels}", "--require-hashes", "--only-binary=:all:",
        "--no-deps", "--no-compile", "--requirement", str(lock),
    ], check=True)
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True)


if __name__ == "__main__":
    install(Path(sys.argv[1]), Path(sys.argv[2]))
