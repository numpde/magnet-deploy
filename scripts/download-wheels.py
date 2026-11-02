"""Acquire locked wheels directly into the shared pool with pip."""

import fcntl
import hashlib
import json
import os
import runpy
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import venv


POOL = Path("/pool")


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


def download(python, lock, *options, index, catalog=None, direct=None):
    command = [
        str(python), "-m", "pip", "--isolated", "--disable-pip-version-check", "download", "--require-hashes",
        "--only-binary=:all:", "--no-deps", f"--find-links={POOL}",
        f"--dest={POOL}", "--no-cache-dir", "-r", str(lock), *options,
    ]
    # Let pip decide whether the selected pool already supplies the whole lock.
    if subprocess.run([*command, "--no-index"]).returncode == 0:
        return
    command += ["--index-url", index]
    if catalog is not None:
        command += ["--find-links", catalog]
    if direct is not None:
        command.append(direct)
    subprocess.run(command, check=True)


def shared_acquire(tool, lock, index, *sources):
    """Project the issuer lock and let the shared publisher own the pool."""
    with tempfile.TemporaryDirectory(prefix='magnet-wheel-selection-') as temporary:
        projection = Path(temporary) / 'pylock.selection.toml'
        command = [sys.executable, '-I', '-S', str(tool), 'locate', '--lock', str(lock),
                   '--index-url', index, '--pool', str(POOL)]
        for source in sources:
            command.extend(('--source', source))
        try:
            with projection.open('xb') as output:
                subprocess.run(command, stdout=output, check=True)
            subprocess.run([sys.executable, '-I', '-S', str(tool), 'acquire',
                            '--lock', str(projection), '--source-lock', str(lock), '--pool', str(POOL)], check=True)
        except subprocess.CalledProcessError as error:
            raise SystemExit(f'Cannot acquire locked wheels: the shared tool exited with status {error.returncode}; its diagnostic is shown above.') from None


def main():
    inputs = Path("/input")
    release = json.loads((inputs / "provider-core-release.json").read_text())
    native = sys.argv[2] == "native"
    lock_name = "provider-core-native-install.lock" if native else "provider-core-install.lock"
    hash_name = "native_install_lock_sha256" if native else "install_lock_sha256"
    if hashlib.sha256((inputs / lock_name).read_bytes()).hexdigest() != release.get(hash_name):
        raise SystemExit("Cannot download SDK dependencies: the captured install lock does not match the release pin.")
    try:
        locked = runpy.run_path(str(inputs / 'stage-wheels.py'))['requirements']((inputs / lock_name).read_bytes())
        expected = locked.get(('provider-core', release['version']))
        if expected != {release['wheel_sha256']} or sum(name == 'provider-core' for name, _ in locked) != 1:
            raise ValueError('SDK wheel pin differs')
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit('Cannot download SDK dependencies: the install lock does not select exactly the pinned SDK wheel.') from None
    if sys.argv[2] == "common":
        index = "https://pypi.org/simple"
        try:
            subprocess.run([
                sys.executable, "-I", str(inputs / "acquire-wheelhouse-tool.py"),
                str(POOL), str(inputs / "wheelhouse-tool-release.json"),
            ], check=True)
        except subprocess.CalledProcessError as error:
            raise SystemExit(f"Cannot prepare the shared wheelhouse tool: acquisition exited with status {error.returncode}.") from None
        with tempfile.TemporaryDirectory(prefix='magnet-wheel-tool-') as temporary:
            tool = Path(temporary) / 'wheelhouse-tool.pyz'
            try:
                subprocess.run([sys.executable, '-I', str(inputs / 'provider-wheel-report.py'),
                                'tool', str(POOL), str(inputs / 'wheelhouse-tool-release.json'), str(tool)], check=True)
            except subprocess.CalledProcessError as error:
                raise SystemExit(f'Cannot prepare the shared wheelhouse tool: capture exited with status {error.returncode}; its diagnostic is shown above.') from None
            offline = [sys.executable, '-I', '-m', 'pip', '--isolated', 'install', '--dry-run',
                       '--ignore-installed', '--no-index', '--no-deps', '--no-cache-dir',
                       '--require-hashes', '--only-binary=:all:', f'--find-links={POOL}',
                       '-r', str(inputs / 'requirements.lock'), '-r', str(inputs / lock_name)]
            directory = os.open(POOL, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(directory, fcntl.LOCK_SH)
                offline_result = subprocess.run(offline, pass_fds=(directory,)).returncode
            finally:
                os.close(directory)
            if offline_result == 0:
                return
            if offline_result < 0:
                print('Offline wheel selection was interrupted; no source lookup was started.', file=sys.stderr)
                raise SystemExit(128 - offline_result)
            print('Offline selection did not complete; looking up the locked package sources.', file=sys.stderr)
            shared_acquire(tool, inputs / 'requirements.lock', index)
            version, digest = release['version'], release['wheel_sha256']
            name = f'provider_core-{version}-py3-none-any.whl'
            origin = f'https://github.com/numpde/nmr-provider-tools/releases/download/v{version}/{name}'
            shared_acquire(tool, inputs / lock_name, index, f'{origin}#sha256={digest}')
        return
    else:
        declaration = (inputs / "Dockerfile.lock").read_text().splitlines()
        compiler = json.loads(next(line.removeprefix("ENTRYPOINT ") for line in declaration
                                   if line.startswith("ENTRYPOINT ")))
        catalog = compiler[compiler.index("--find-links") + 1]
        index = compiler[compiler.index("--index-url") + 1]

        download(sys.executable, inputs / "build-requirements.lock", index=index)
        venv.create("/tmp/backend", with_pip=True, symlinks=True)
        python = Path("/tmp/backend/bin/python")
        subprocess.run([
            str(python), "-m", "pip", "--isolated", "--disable-pip-version-check", "install", "--no-index", "--no-cache-dir",
            f"--find-links={POOL}", "--require-hashes",
            "--only-binary=:all:", "--no-deps", "-r", str(inputs / "build-requirements.lock"),
        ], check=True)
        download(python, inputs / "requirements.lock", "--no-binary=antlr4-python3-runtime",
                 "--no-build-isolation", index=index, catalog=catalog)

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
    try:
        with routing(sys.argv[1]):
            main()
    except OSError as error:
        detail = os.strerror(error.errno) if error.errno else 'local I/O failed'
        raise SystemExit(f'Cannot prepare locked wheels: {detail}.') from None
