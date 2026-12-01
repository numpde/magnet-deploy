#!/usr/bin/env python3
"""Select the three native runner locks using the runner's Python."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from acquisition_tool.installer.tools.adapters.pip_install import pip_command


def report():
    pool = Path('/pool')
    inputs = Path('/input')
    directory = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_SH)
        with tempfile.TemporaryDirectory(prefix='runner-wheel-report-') as temporary:
            root = Path(temporary)
            environment = root / 'backend'
            # Bootstrap progress belongs on stderr; stdout contains only the report.
            bootstrap = (
                "from pathlib import Path; import sys; "
                "from acquisition_tool.installer.tools.installer import create_environment; "
                "create_environment(Path(sys.argv[1]))"
            )
            subprocess.run([sys.executable, '-I', '-B', '-c', bootstrap, str(environment)],
                           check=True, stdout=sys.stderr, pass_fds=(directory,))
            python = str(environment / 'bin/python')
            base = [*pip_command(python), 'install', '--ignore-installed',
                    '--no-index', '--no-deps', '--no-cache-dir', '--require-hashes',
                    '--only-binary=:all:', f'--find-links={pool}']
            reports = {}
            for name, lock, extra in (
                ('build', inputs / 'build-requirements.lock', ()),
                ('science', inputs / 'requirements.lock', ('--no-binary=antlr4-python3-runtime', '--no-build-isolation')),
                ('sdk', inputs / 'dependencies/provider-core-native.lock', ()),
            ):
                if name == 'science':
                    subprocess.run(base + ['-r', str(inputs / 'build-requirements.lock')], check=True,
                                   stdout=sys.stderr, pass_fds=(directory,))
                output = root / f'{name}.json'
                subprocess.run(base + ['--dry-run', '--report', str(output), *extra, '-r', str(lock)],
                               check=True, stdout=sys.stderr, pass_fds=(directory,))
                reports[name] = json.loads(output.read_text())
            print(json.dumps(reports))
    finally:
        os.close(directory)


if __name__ == '__main__':
    try:
        report()
    except subprocess.CalledProcessError as error:
        print(f'Cannot select runner wheels: the offline environment setup or pip exited with status {error.returncode}; its diagnostic is shown above.', file=sys.stderr)
        sys.exit(error.returncode if 0 < error.returncode < 256 else 1)
    except (OSError, ValueError) as error:
        detail = os.strerror(error.errno) if isinstance(error, OSError) and error.errno else 'local report preparation failed'
        print(f'Cannot select runner wheels: {detail}.', file=sys.stderr)
        sys.exit(2)
