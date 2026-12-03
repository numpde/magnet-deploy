"""Build fixed Magnet profiles offline from committed source and locked wheels."""

import argparse
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tomllib

from make.runtime import ROOT, Runtime
from make.image_profiles import PROFILES, RUNNER_TARGET
from make.bootstrap.acquisition.tools.work import checkout_image_lease, retained_run, write_record


def runner_identity(source, runner):
    return runpy.run_path(
        str(source / 'models' / runner / 'magnet_runner_contracts' / f'runner_{runner}' / 'identity.py')
    )


def product_inventory(source, product):
    declaration = tomllib.loads((source / 'products' / product / 'provider-deployment.toml').read_text())
    implementations = []

    for path in declaration['implementation_manifests']:
        manifest = tomllib.loads((source / path).read_text())
        item = {'implementation_ref': manifest['implementation_ref']}

        if 'runner_ref' in manifest:
            identity = runner_identity(source, manifest['runner_ref'])

            item.update(runner_ref=identity['RUNNER_REF'], runner_contract_id=identity['RUNNER_CONTRACT_ID'])

        implementations.append(item)

    # The Dockerfile compares this selection with the installed product before
    # labelling it. Retirement still uses that existing product discriminator.
    return json.dumps(
        {'product_id': product, 'implementations': implementations},
        sort_keys=True,
        separators=(',', ':')
    )


def require_bases(runtime, dockerfile):
    # RUN's network restriction does not prevent FROM/frontend pulls. Admit
    # these fixed recipes' pinned external images before invoking BuildKit.
    stages = {'scratch'}

    images = []

    for line in dockerfile.read_text().splitlines():
        fields = line.split()

        if line.startswith('# syntax='):
            images.append(line.removeprefix('# syntax='))
        elif fields[:1] == ['FROM']:
            reference = fields[1]

            if reference not in stages:
                images.append(reference)

            if (len(fields) == 4) and (fields[2] == 'AS'):
                stages.add(fields[3])

    if (not images) or any(not re.fullmatch(r'[^\s]+@sha256:[0-9a-f]{64}', image) for image in images):
        raise ValueError('Cannot build Magnet offline: every external base and frontend must be pinned by digest in the selected Dockerfile')

    runtime.run(runtime.docker + ['image', 'inspect', *images], stdout=subprocess.DEVNULL)


def build(runtime, profile, pool):
    # Repository/object overrides must not redirect this checkout's source
    # admission or the materializer's Git blob reader.
    runtime.environment = {
        key: value
        for (key, value) in runtime.environment.items()
        if not key.startswith('GIT_') and (key != 'TAR_OPTIONS')
    }

    with checkout_image_lease(ROOT, exclusive=True):
        changes = runtime.run(
            ['git', 'status', '--porcelain', '--untracked-files=all'],
            capture_output=True,
            text=True
        ).stdout

        if changes:
            raise ValueError('Cannot build Magnet: commit or isolate worktree changes so the captured revision describes the selected source')

        revision = runtime.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()

        request = {
            'profile': profile,
            'engine': runtime.docker[-1],
            'revision': revision,
            'dependencies': [],
            'wheelhouse': str(pool),
        }

        with retained_run(ROOT, 'build', request, 'images.json') as run:
            print(f'Build record: {run}', file=sys.stderr)
            build_captured(runtime, profile, pool, revision, run)


def build_captured(runtime, profile, pool, revision, run):
    """Build one admitted revision and retain the actual immutable output."""
    (role, selection) = PROFILES[profile]
    context = run / 'inputs/context'

    context.mkdir()
    source = context / 'source' if role == 'provider' else context

    if role == 'provider':
        source.mkdir()

    coordinates = [selection] if role == 'provider' else [selection, RUNNER_TARGET]

    captured = runtime.run(
        [
            'bash',
            str(ROOT / 'scripts/image-build-inputs.sh'),
            'materialize',
            role,
            revision,
            'linux/amd64',
            *coordinates,
            str(source),
        ],
        capture_output=True,
        text=True,
    ).stdout.strip()

    expected = {
        'org.opencontainers.image.revision': revision,
        'io.magnet.image.input-id': captured,
        'io.magnet.image.role': role,
    }

    staging = [sys.executable, '-I', '-B', str(source / 'scripts/stage-wheels.py')]

    if role == 'provider':
        runtime.run(staging + [str(source), str(pool)])
        (source / '.wheelhouse').rename(context / '.wheelhouse')
        dockerfile = 'source/containers/provider/Dockerfile'
        inventory = product_inventory(source, selection)
        arguments = ['--build-arg', 'PROVIDER_CONTRACT_INVENTORY=' + inventory]
        expected['io.magnet.provider.contract-inventory.v2'] = inventory
    else:
        runtime.run(staging + ['native', str(source), str(pool), *coordinates])
        dockerfile = f'models/{selection}/runner/Dockerfile.runner'
        identity = runner_identity(source, selection)

        arguments = [
            '--build-arg',
            'RUNNER_TARGET=' + RUNNER_TARGET,
            '--build-arg',
            'RUNNER_REF=' + identity['RUNNER_REF'],
            '--build-arg',
            'RUNNER_CONTRACT_ID=' + identity['RUNNER_CONTRACT_ID'],
        ]

        expected.update(
            {
                'io.magnet.runner.ref': identity['RUNNER_REF'],
                'io.magnet.runner.contract-id': identity['RUNNER_CONTRACT_ID'],
                'io.magnet.runner.target': RUNNER_TARGET,
            }
        )

    receipt = context.parent / 'image-id'

    require_bases(runtime, context / dockerfile)

    command = runtime.docker + [
        'build',
        '--builder',
        'default',
        '--pull=false',
        '--network',
        'none',
        '--platform',
        'linux/amd64',
        '--iidfile',
        str(receipt),
        '--file',
        dockerfile,
        '--build-arg',
        'SOURCE_REVISION=' + revision,
        '--build-arg',
        'IMAGE_INPUT_ID=' + captured,
        *arguments,
        '-',
    ]

    # Stream only the materializer's closed source set and restricted
    # offline wheel grant, never the checkout or the entire cache.
    with (
        (run / 'logs/build.log').open('xb') as build_log,
        subprocess.Popen(
            ['tar', '-C', str(context), '-cf', '-', '.'],
            env=runtime.environment,
            stdout=subprocess.PIPE
        ) as archive,
    ):
        os.fchmod(build_log.fileno(), 0o600)

        try:
            runtime.run(command, stdin=archive.stdout, stdout=build_log, stderr=subprocess.STDOUT)
        finally:
            archive.stdout.close()

    if archive.returncode:
        raise subprocess.CalledProcessError(archive.returncode, archive.args)

    image = receipt.read_text().strip()

    observed = json.loads(
        runtime.run(runtime.docker + ['image', 'inspect', image], capture_output=True, text=True).stdout
    )[0]

    labels = observed['Config']['Labels']

    if any((labels.get(key) != value) for (key, value) in expected.items()):
        raise ValueError('Cannot publish the Magnet image tag: the built image does not identify the selected source and profile; the untagged image is retained')

    tag = f'magnet-deploy/{profile}:local'

    runtime.run(runtime.docker + ['tag', observed['Id'], tag])
    write_record(run / 'images.json', {'images': [{'tag': tag, 'id': observed['Id']}]})
    print(f'Built {tag}: {observed["Id"]}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument('--host', required=True)
    parser.add_argument('--profile', required=True, choices=PROFILES)
    parser.add_argument('--pool', type=Path, required=True)
    arguments = parser.parse_args()

    build(Runtime(arguments.host, ''), arguments.profile, arguments.pool.absolute())


if __name__ == '__main__':
    main()
