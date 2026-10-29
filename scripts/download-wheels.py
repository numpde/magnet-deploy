"""Populate a private download stage with pip; the host publishes after retirement."""

import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import time
import venv


POOL = Path("/pool")
STAGE = Path("/stage")
PIP_CACHE = Path("/cache")


@contextmanager
def routing(interface):
    if interface == "system":
        yield
        return
    ready = Path("/tmp/proxy-port")
    proxy = subprocess.Popen([
        sys.executable, "-I", "/input/wheelhouse-proxy.py", "--interface", interface,
        "--ready-file", str(ready),
    ])
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            if proxy.poll() is not None or time.monotonic() >= deadline:
                raise SystemExit("Cannot download wheels: the selected interface proxy did not become ready.")
            time.sleep(0.05)
        port = ready.read_text().strip()
        if not port.isdecimal() or not 0 < int(port) < 65536:
            raise SystemExit("Cannot download wheels: the interface proxy returned an invalid listener port.")
        url = f"http://127.0.0.1:{port}"
        os.environ.update(HTTP_PROXY=url, HTTPS_PROXY=url, http_proxy=url, https_proxy=url,
                          NO_PROXY="", no_proxy="", ALL_PROXY="", all_proxy="")
        yield
    finally:
        primary_failure = sys.exc_info()[0] is not None
        if proxy.poll() is None:
            proxy.terminate()
            try:
                proxy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy.kill()
                try:
                    proxy.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    message = "Cannot confirm interface proxy retirement; acquisition container cleanup is still required."
                    if not primary_failure:
                        raise SystemExit(message) from None
                    print(message, file=sys.stderr)


def download(python, lock, *options, index, catalogs=(), direct=None):
    command = [
        str(python), "-m", "pip", "--isolated", "--disable-pip-version-check", "download", "--require-hashes",
        "--only-binary=:all:", "--no-deps", f"--find-links={POOL}",
        f"--dest={STAGE}", f"--cache-dir={PIP_CACHE}", "-r", str(lock), *options,
    ]
    # Let pip decide whether the selected pool already supplies the whole lock.
    if subprocess.run([*command, "--no-index"]).returncode == 0:
        return
    command += ["--index-url", index]
    for catalog in catalogs:
        command += ["--find-links", catalog]
    if direct is not None:
        command.append(direct)
    subprocess.run(command, check=True)


def seed_pool():
    # Pip owns mutable destination names; cached bytes remain on the RO mount.
    for source in POOL.iterdir():
        if source.is_symlink() or not source.is_file():
            continue
        if source.name.endswith((".whl", ".tar.gz")):
            (STAGE / source.name).symlink_to(source)


def main():
    (STAGE / ".tmp").mkdir(mode=0o700)
    seed_pool()
    inputs = Path("/input")
    release = json.loads((inputs / "provider-core-release.json").read_text())
    native = sys.argv[2] == "native"
    lock_name = "provider-core-native-install.lock" if native else "provider-core-install.lock"
    hash_name = "native_install_lock_sha256" if native else "install_lock_sha256"
    if hashlib.sha256((inputs / lock_name).read_bytes()).hexdigest() != release.get(hash_name):
        raise SystemExit("Cannot download SDK dependencies: the captured install lock does not match the release pin.")
    if sys.argv[2] == "common":
        index = "https://pypi.org/simple"
        download(sys.executable, inputs / "requirements.lock", index=index)
    else:
        declaration = (inputs / "Dockerfile.lock").read_text().splitlines()
        compiler = json.loads(next(line.removeprefix("ENTRYPOINT ") for line in declaration
                                   if line.startswith("ENTRYPOINT ")))
        catalogs = tuple(compiler[index + 1] for index, value in enumerate(compiler)
                         if value == "--find-links")
        index = compiler[compiler.index("--index-url") + 1]

        download(sys.executable, inputs / "build-requirements.lock", index=index)
        venv.create("/tmp/backend", with_pip=True, symlinks=True)
        python = Path("/tmp/backend/bin/python")
        subprocess.run([
            str(python), "-m", "pip", "--isolated", "--disable-pip-version-check", "install", "--no-index", "--no-cache-dir",
            f"--find-links={POOL}", f"--find-links={STAGE}", "--require-hashes",
            "--only-binary=:all:", "--no-deps", "-r", str(inputs / "build-requirements.lock"),
        ], check=True)
        download(python, inputs / "requirements.lock", "--no-binary=antlr4-python3-runtime",
                 "--no-build-isolation", index=index, catalogs=catalogs)

    version, digest = release["version"], release["wheel_sha256"]
    name = f"provider_core-{version}-py3-none-any.whl"
    cached = POOL / name
    cached_matches = False
    if not cached.is_symlink() and cached.is_file():
        with cached.open("rb") as stream:
            cached_matches = hashlib.file_digest(stream, "sha256").hexdigest() == digest
    origin = (cached.as_uri() if cached_matches else
              f"https://github.com/numpde/nmr-provider-tools/releases/download/v{version}/{name}")
    # An explicit candidate keeps the owned package off the third-party index.
    download(sys.executable, inputs / lock_name, index=index,
             direct=f"provider-core @ {origin}#sha256={digest}")


if __name__ == "__main__":
    with routing(sys.argv[1]):
        main()
