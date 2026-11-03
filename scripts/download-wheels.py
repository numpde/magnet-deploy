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

from pip._vendor.packaging.tags import sys_tags
from pip._vendor.packaging.utils import InvalidWheelFilename, parse_wheel_filename
from pip._vendor.packaging.version import Version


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


def shared_acquire(tool, lock, index, *sources, required_sources=()):
    """Project the issuer lock and let the shared publisher own the pool."""
    with tempfile.TemporaryDirectory(prefix='magnet-wheel-selection-') as temporary:
        projection = Path(temporary) / 'pylock.selection.toml'
        command = [sys.executable, '-I', '-S', str(tool), 'locate', '--lock', str(lock),
                   '--index-url', index, '--pool', str(POOL)]
        for source in sources:
            command.extend(('--source', source))
        for source in required_sources:
            command.extend(('--require-source', source))
        try:
            with projection.open('xb') as output:
                subprocess.run(command, stdout=output, check=True)
            acquisition = [sys.executable, '-I', '-S', str(tool), 'acquire',
                           '--lock', str(projection), '--source-lock', str(lock), '--pool', str(POOL)]
            for source in required_sources:
                acquisition.extend(('--require-sdist', source))
            subprocess.run(acquisition, check=True)
        except subprocess.CalledProcessError as error:
            raise SystemExit(f'Cannot acquire locked wheels: the shared tool exited with status {error.returncode}; its diagnostic is shown above.') from None


def offline_native(inputs, directory):
    """Check the native locks using the target interpreter and offline backend."""
    with tempfile.TemporaryDirectory(prefix='magnet-native-backend-') as temporary:
        try:
            venv.create(temporary, with_pip=True, symlinks=True)
        except subprocess.CalledProcessError as error:
            raise SystemExit(f'Cannot check runner wheels: creating the offline Python environment failed with status {error.returncode}.') from None
        python = str(Path(temporary) / 'bin/python')
        base = [python, '-I', '-m', 'pip', '--isolated', 'install', '--ignore-installed',
                '--no-index', '--no-deps', '--no-cache-dir', '--require-hashes',
                '--only-binary=:all:', f'--find-links={POOL}']
        commands = [
            base + ['-r', str(inputs / 'build-requirements.lock')],
            base + ['--dry-run', '--no-binary=antlr4-python3-runtime', '--no-build-isolation',
                    '-r', str(inputs / 'requirements.lock')],
            base + ['--dry-run', '-r', str(inputs / 'provider-core-native-install.lock')],
        ]
        for command in commands:
            status = subprocess.run(command, pass_fds=(directory,)).returncode
            if status:
                return status
    return 0


def verify_cached_antlr(inputs):
    """Refuse a conflicting required source before looking up packages."""
    try:
        staging = runpy.run_path(str(inputs / 'stage-wheels.py'))
        pins = staging['requirements']((inputs / 'requirements.lock').read_bytes())
    except (OSError, ValueError, KeyError):
        raise SystemExit('Cannot check runner wheels: the target lock could not be read or is invalid; no runner source lookup was started.') from None
    matches = [(version, hashes) for (name, version), hashes in pins.items()
               if name == 'antlr4-python3-runtime']
    if len(matches) != 1:
        raise SystemExit('Cannot check runner wheels: the target lock must pin one ANTLR source.')
    version, hashes = matches[0]
    source = POOL / f'antlr4-python3-runtime-{version}.tar.gz'
    try:
        with staging['regular_file'](source) as archive:
            digest = hashlib.file_digest(archive, 'sha256').hexdigest()
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        raise SystemExit('Cannot check runner wheels: the cached ANTLR source is not a readable regular file; it was preserved.') from None
    if digest not in hashes:
        raise SystemExit('Cannot check runner wheels: the cached ANTLR source does not match the target lock; it was preserved.')


def refuse_conflicting_wheels(inputs, locks):
    """Refuse corrupt compatible wheels only when no valid locked alternative exists."""
    staging = runpy.run_path(str(inputs / 'stage-wheels.py'))
    tags = set(sys_tags())
    for lock, source_only in locks:
        expected = {(name, Version(version)): hashes for (name, version), hashes in
                    staging['requirements'](lock.read_bytes()).items() if name not in source_only}
        valid = set()
        conflicts = {}
        for candidate in POOL.glob('*.whl'):
            try:
                name, version, _, wheel_tags = parse_wheel_filename(candidate.name)
            except InvalidWheelFilename:
                continue
            identity = (name, version)
            if identity not in expected or not tags.intersection(wheel_tags):
                continue
            try:
                with staging['regular_file'](candidate) as wheel:
                    checksum = hashlib.file_digest(wheel, 'sha256').hexdigest()
            except (OSError, ValueError):
                conflicts[identity] = (candidate.name, 'cannot be read as a regular file')
                continue
            if checksum in expected[identity]:
                valid.add(identity)
            else:
                conflicts[identity] = (candidate.name, 'does not match its lock')
        for identity, (name, reason) in conflicts.items():
            if identity not in valid:
                raise SystemExit(f'Cannot acquire wheels: cached wheel {name!r} {reason}; it was preserved.')


def ensure_tool(inputs):
    try:
        subprocess.run([
            sys.executable, '-I', str(inputs / 'acquire-wheelhouse-tool.py'),
            str(POOL), str(inputs / 'wheelhouse-tool-release.json'),
        ], check=True)
    except subprocess.CalledProcessError as error:
        raise SystemExit(f'Cannot prepare the shared wheelhouse tool: acquisition exited with status {error.returncode}.') from None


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
    if native:
        try:
            declaration = (inputs / 'Dockerfile.lock').read_text().splitlines()
            compiler = json.loads(next(line.removeprefix('ENTRYPOINT ') for line in declaration
                                       if line.startswith('ENTRYPOINT ')))
            index = compiler[compiler.index('--index-url') + 1]
        except (StopIteration, ValueError, IndexError, TypeError):
            raise SystemExit('Cannot acquire runner wheels: the target lock compiler does not declare a usable package index.') from None
    else:
        index = 'https://pypi.org/simple'
        # The common pool must include the tool used by the provider image build.
        ensure_tool(inputs)
    offline = [sys.executable, '-I', '-m', 'pip', '--isolated', 'install', '--dry-run',
               '--ignore-installed', '--no-index', '--no-deps', '--no-cache-dir',
               '--require-hashes', '--only-binary=:all:', f'--find-links={POOL}',
               '-r', str(inputs / 'requirements.lock'), '-r', str(inputs / lock_name)]
    directory = os.open(POOL, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH)
        if native:
            verify_cached_antlr(inputs)
        offline_result = (offline_native(inputs, directory) if native else
                          subprocess.run(offline, pass_fds=(directory,)).returncode)
        if offline_result not in (0, 2, 130, 137, 143) and offline_result > 0:
            locks = [(inputs / 'requirements.lock', {'antlr4-python3-runtime'} if native else set()),
                     (inputs / lock_name, set())]
            if native:
                locks.append((inputs / 'build-requirements.lock', set()))
            try:
                refuse_conflicting_wheels(inputs, locks)
            except (OSError, ValueError, KeyError):
                raise SystemExit('Cannot check cached wheels: the dependency locks or wheelhouse could not be read.') from None
    finally:
        os.close(directory)
    if offline_result == 0:
        return
    if offline_result == 2:
        print('Offline wheel selection failed or was interrupted; no source lookup was started.', file=sys.stderr)
        raise SystemExit(2)
    if offline_result < 0 or offline_result in (130, 137, 143):
        print('Offline wheel selection was interrupted; no source lookup was started.', file=sys.stderr)
        raise SystemExit(128 - offline_result if offline_result < 0 else offline_result)
    print('Offline selection did not complete; looking up the locked package sources.', file=sys.stderr)
    if native:
        ensure_tool(inputs)
    with tempfile.TemporaryDirectory(prefix='magnet-wheel-tool-') as temporary:
        tool = Path(temporary) / 'wheelhouse-tool.pyz'
        try:
            subprocess.run([sys.executable, '-I', str(inputs / 'provider-wheel-report.py'),
                            'tool', str(POOL), str(inputs / 'wheelhouse-tool-release.json'), str(tool)], check=True)
        except subprocess.CalledProcessError as error:
            raise SystemExit(f'Cannot prepare the shared wheelhouse tool: capture exited with status {error.returncode}; its diagnostic is shown above.') from None
        if native:
            try:
                science = runpy.run_path(str(inputs / 'stage-wheels.py'))['requirements']((inputs / 'requirements.lock').read_bytes())
                versions = [version for name, version in science if name == 'torch']
                sources = json.loads((inputs / 'torch-sources.json').read_text())
            except (ValueError, KeyError, TypeError):
                raise SystemExit('Cannot acquire runner wheels: the target lock or its Torch source declaration is malformed.') from None
            if (len(versions) != 1 or not isinstance(sources, dict)
                    or not isinstance(sources.get(versions[0]), str)):
                raise SystemExit('Cannot acquire runner wheels: the target lock has no declared Torch source for its pinned version.')
            shared_acquire(tool, inputs / 'build-requirements.lock', index)
            shared_acquire(tool, inputs / 'requirements.lock', index, sources[versions[0]],
                           required_sources=('antlr4-python3-runtime',))
        else:
            shared_acquire(tool, inputs / 'requirements.lock', index)
        version, digest = release['version'], release['wheel_sha256']
        name = f'provider_core-{version}-py3-none-any.whl'
        origin = f'https://github.com/numpde/nmr-provider-tools/releases/download/v{version}/{name}'
        shared_acquire(tool, inputs / lock_name, index, f'{origin}#sha256={digest}')
    return


if __name__ == "__main__":
    try:
        with routing(sys.argv[1]):
            main()
    except OSError as error:
        detail = os.strerror(error.errno) if error.errno else 'local I/O failed'
        raise SystemExit(f'Cannot prepare locked wheels: {detail}.') from None
