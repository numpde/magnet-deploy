"""Project the selected Magnet runners into their existing scientific checks."""

import argparse
from pathlib import Path

from hub.deployment import write_argv
from hub.work import read_record, write_record


def model_directory(run: Path, role: str) -> Path:
    """Locate the model package from its selected runner Dockerfile."""
    selection = read_record(run / 'inputs/image-selection/deployment.json')['services'][role]
    declarations = read_record(run / 'inputs/build-profiles.json')['x-build-targets']

    return Path(declarations[selection['profile']]['build']['dockerfile']).parent.parent


def plan(*, source: Path, run: Path) -> None:
    """Qualify every native dependency of this selected provider product."""
    rendered = read_record(run / 'inputs/rendered.json')
    selection = read_record(run / 'inputs/image-selection/deployment.json')['services']
    roles = list(rendered['services']['provider']['depends_on'])

    if not roles:
        raise ValueError('Cannot qualify Magnet models: the selected provider has no native dependencies')

    write_argv(run / 'inputs/model-roles.argv', roles)

    for role in roles:
        directory = run / 'inputs/model' / role

        directory.mkdir(parents=True)
        overlay = source / model_directory(run, role) / 'runner/serve-check.compose.yml'

        if not overlay.is_file():
            raise FileNotFoundError(f'Cannot qualify {role}: its scientific check declaration is missing at {overlay}')

        write_argv(
            directory / 'render.argv',
            [
                str(overlay),
                selection['provider']['image'],
                rendered['services'][role]['platform'],
            ],
        )


def isolate(*, source: Path, run: Path, role: str) -> None:
    """Keep one actual runner, its scientific client and fresh session volumes."""
    directory = run / 'inputs/model' / role
    rendered = read_record(directory / 'rendered.json')
    selection = read_record(run / 'inputs/image-selection/deployment.json')['services']
    runner = dict(rendered['services'][role], image=selection[role]['image'])
    client = dict(rendered['services']['provider-check'], image=selection['provider']['image'])

    for service in (runner, client):
        service.pop('build', None)
        service.pop('depends_on', None)

    model = model_directory(run, role)

    client['volumes'] = [
        *client.get('volumes', []),
        {
            'type': 'bind',
            'source': str(source / model),
            'target': '/reviewed-root/' + model.as_posix(),
            'read_only': True,
            'bind': {'create_host_path': False},
        },
    ]

    volume_names = {
        binding['source']
        for service in (runner, client)
        for binding in service.get('volumes', [])
        if binding['type'] == 'volume'
    }

    volumes = {}

    for name in volume_names:
        declaration = dict(rendered['volumes'][name])

        if declaration.get('external'):
            raise ValueError(f'Cannot isolate {role}: scientific session volume {name} is external')

        declaration.pop('name', None)
        volumes[name] = declaration

    write_record(
        directory / 'compose.json',
        {
            'services': {role: runner, 'provider-check': client},
            'volumes': volumes,
        },
    )


def result(run: Path) -> None:
    """Record the immutable images whose checks actually completed."""
    selection = read_record(run / 'inputs/image-selection/deployment.json')['services']
    roles = (run / 'inputs/model-roles.argv').read_bytes().decode().split('\0')[:-1]

    write_record(
        run / 'tests.json',
        {
            'implementations': roles,
            'images': [
                {'profile': selection[role]['profile'], 'id': selection[role]['image']}
                for role in ['provider', *roles]
            ],
        },
    )


def main() -> None:
    """Project one fixed phase of the selected deployment's scientific check."""
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument('phase', choices=('plan', 'isolate', 'result'))
    parser.add_argument('run', type=Path)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--role')
    arguments = parser.parse_args()

    if arguments.phase == 'plan':
        plan(source=arguments.source, run=arguments.run)
    elif arguments.phase == 'isolate':
        isolate(source=arguments.source, run=arguments.run, role=arguments.role)
    else:
        result(arguments.run)


if __name__ == '__main__':
    main()
