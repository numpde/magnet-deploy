#!/usr/bin/env python3
"""Select the provider's locked wheels in the provider Python environment."""

import fcntl
import json
import os
import runpy
import hashlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


class ToolUnavailable(ValueError):
    pass


class ToolPinInvalid(ValueError):
    pass


def report(bundle_name=None, bundle_sha256=None):
    pool = Path('/pool')
    directory = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH)
        with tempfile.TemporaryDirectory(prefix='provider-wheel-report-') as temporary:
            report = Path(temporary) / 'report.json'
            command = [
                sys.executable, '-I', '-m', 'pip', '--isolated', 'install',
                '--dry-run', '--ignore-installed', '--no-index', '--no-deps',
                '--no-cache-dir', '--require-hashes', '--only-binary=:all:', '--find-links', str(pool),
                '--report', str(report), '-r', '/input/requirements.lock',
                '-r', '/input/dependencies/provider-core-api.lock',
            ]
            if bundle_name is not None:
                if (not re.fullmatch(r'provider_core-[0-9]+\.[0-9]+\.[0-9]+-py3-none-any\.whl', bundle_name)
                        or not re.fullmatch(r'[0-9a-f]{64}', bundle_sha256 or '')):
                    raise ValueError('invalid explicit SDK wheel identity')
                command.append(f'file:///bundle/{bundle_name}#sha256={bundle_sha256}')
            subprocess.run(command, check=True, stdout=sys.stderr, pass_fds=(directory,))
            sys.stdout.buffer.write(report.read_bytes())
    finally:
        os.close(directory)


def verify_selection(context, selection, *, native=False):
    """Bind the selected SDK wheel to its captured release pin."""
    context = Path(context)
    release = runpy.run_path(str(context / 'scripts/stage-wheels.py'))['verify_release'](context, native=native)[0]
    entries = json.loads(Path(selection).read_text())
    name = f"provider_core-{release['version']}-py3-none-any.whl"
    matching = [entry for entry in entries if entry['filename'] == name]
    if len(matching) != 1 or matching[0]['sha256'] != release['wheel_sha256']:
        raise ValueError('the selected provider-core wheel does not match its release pin')


def capture_tool(pool, pin, destination):
    release = json.loads(Path(pin).read_text())
    if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', release['version']) or not re.fullmatch(r'[0-9a-f]{64}', release['sha256']):
        raise ToolPinInvalid('invalid tool pin')
    name = f"wheelhouse-tool-{release['version']}.pyz"
    directory = os.open(pool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH)
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError as error:
            raise ToolUnavailable('the pinned tool is absent') from error
        with os.fdopen(descriptor, 'rb') as source:
            metadata = os.fstat(source.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 16 * 1024 * 1024:
                raise ToolUnavailable('the pinned tool is not a regular file or exceeds its size limit')
            with open(destination, 'xb') as target:
                shutil.copyfileobj(source, target)
        with open(destination, 'rb') as captured:
            if hashlib.file_digest(captured, 'sha256').hexdigest() != release['sha256']:
                raise ToolUnavailable('the pinned tool has different bytes')
    finally:
        os.close(directory)


if __name__ == '__main__':
    if len(sys.argv) == 1 or (len(sys.argv) == 4 and sys.argv[1] == 'bundle'):
        try:
            report(*(sys.argv[2:] if len(sys.argv) == 4 else ()))
        except subprocess.CalledProcessError as error:
            print(f'Cannot select provider wheels: offline pip exited with status {error.returncode}; its diagnostic is shown above.', file=sys.stderr)
            sys.exit(error.returncode if 0 < error.returncode < 256 else 1)
        except OSError as error:
            detail = os.strerror(error.errno) if error.errno else 'local I/O failed'
            print(f'Cannot select provider wheels: {detail}.', file=sys.stderr)
            sys.exit(2)
        except ValueError:
            print('Cannot select provider wheels: the explicit SDK wheel identity is invalid.', file=sys.stderr)
            sys.exit(2)
    elif len(sys.argv) == 4 and sys.argv[1] in ('verify', 'verify-native'):
        try:
            verify_selection(sys.argv[2], sys.argv[3], native=sys.argv[1] == 'verify-native')
        except (OSError, ValueError, KeyError, TypeError):
            component = 'runner' if sys.argv[1] == 'verify-native' else 'provider'
            print(f'Cannot capture {component} image inputs: the source or selected SDK release could not be verified. No application image build was started.', file=sys.stderr)
            sys.exit(2)
    elif len(sys.argv) == 5 and sys.argv[1] == 'tool':
        try:
            capture_tool(sys.argv[2], sys.argv[3], sys.argv[4])
        except ToolUnavailable as error:
            print(f'Cannot use the shared wheelhouse tool: {error}. Run make packages/wheelhouse to prepare the selected pool.', file=sys.stderr)
            sys.exit(2)
        except (ValueError, KeyError, TypeError):
            print('Cannot use the shared wheelhouse tool: the captured release pin is malformed. No image build was started.', file=sys.stderr)
            sys.exit(2)
        except OSError as error:
            detail = os.strerror(error.errno) if error.errno else 'local I/O failed'
            print(f'Cannot capture the shared wheelhouse tool: {detail}. No image build was started.', file=sys.stderr)
            sys.exit(2)
    else:
        sys.exit(2)
