"""Admit Magnet's selected image inputs and parent-declared native contracts."""

import argparse
import json
from pathlib import Path
import re

from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv
from make.image_profiles import PROFILES, RUNNER_TARGET

ROOT = Path(__file__).resolve().parents[1]


def compose_argv(root, deployment):
    directory = root / 'deployments' / deployment

    if (re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) is None) or not directory.is_dir():
        raise ValueError(f'Cannot select {deployment=}: choose an existing deployment')

    return [
        'compose',
        '--project-directory',
        str(root),
        '--env-file',
        '/dev/null',
        '-f',
        str(root / 'compose/inference.yaml'),
        '-f',
        str(directory / 'compose.yaml'),
        '-f',
        str(root / 'compose/provider.yaml'),
        '-f',
        str(directory / 'provider.yaml'),
    ]


def selected_images(rendered):
    services = rendered['services']
    roles = ('provider', *services['provider']['depends_on'])

    return {services[role]['image']: services[role]['platform'] for role in roles}


def capture_image_queries(root, rendered, revision, inputs):
    """Use the actual image producer's committed-input authority, once per image."""
    selected = selected_images(rendered)
    profiles = {f'magnet-deploy/{profile}:local': profile for profile in PROFILES}

    write_argv(inputs / 'images.argv', list(selected))

    for (index, (reference, platform)) in enumerate(selected.items()):
        if reference not in profiles:
            raise ValueError(f'Cannot start Magnet: {reference!r} is not a maintained image profile')

        (role, selection) = PROFILES[profiles[reference]]
        coordinates = [selection] if role == 'provider' else [selection, RUNNER_TARGET]

        write_argv(
            inputs / f'image-{index}.argv',
            [
                'bash',
                str(root / 'scripts/image-build-inputs.sh'),
                'id',
                role,
                revision,
                platform,
                *coordinates,
            ],
        )


def admit_images(rendered, inspected, inputs):
    """Require source/profile identity and every parent-declared native contract."""
    selected = selected_images(rendered)
    profiles = {f'magnet-deploy/{profile}:local': profile for profile in PROFILES}
    labels_by_image = {}

    for (index, (reference, image)) in enumerate(zip(selected, inspected, strict=True)):
        (role, _) = PROFILES[profiles[reference]]
        required_input_id = (inputs / f'image-{index}.input-id').read_text().strip()
        labels = image['labels']

        if (
            (labels is None) or
            (labels.get('io.magnet.image.input-id') != required_input_id) or
            (labels.get('io.magnet.image.role') != role)
        ):
            raise ValueError(f'Cannot start Magnet: {reference!r} does not match its committed source/profile inputs; rebuild PROFILE={profiles[reference]} with make build')

        labels_by_image[reference] = labels

    parent = labels_by_image[rendered['services']['provider']['image']]
    inventory = json.loads(parent['io.magnet.provider.contract-inventory.v2'])
    contracts = {item['runner_ref']: item['runner_contract_id'] for item in inventory['implementations']}

    selected_refs = {
        PROFILES[profiles[reference]][1]
        for reference in selected
        if PROFILES[profiles[reference]][0] == 'runner'
    }

    if selected_refs != set(contracts):
        raise ValueError('Cannot start Magnet: selected runner profiles do not cover the native contracts declared by the provider image')

    for (reference, labels) in labels_by_image.items():
        (role, selection) = PROFILES[profiles[reference]]

        if role != 'runner':
            continue

        expected = {
            'io.magnet.runner.ref': selection,
            'io.magnet.runner.contract-id': contracts[selection],
            'io.magnet.runner.target': RUNNER_TARGET,
        }

        if any((labels.get(name) != value) for (name, value) in expected.items()):
            raise ValueError(f'Cannot start Magnet: {reference!r} does not provide the native contract required by its selected parent image')


def config_probe(rendered, images, prefix):
    provider = rendered['services']['provider']
    image = images[list(selected_images(rendered)).index(provider['image'])]
    mounts = [binding for binding in provider.get('volumes', []) if binding['type'] == 'bind']

    service_probe(rendered, 'provider', image, prefix, ['validate-startup', provider['command'][1]], mounts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    compose = commands.add_parser('compose')

    compose.add_argument('root', type=Path)
    compose.add_argument('deployment')
    compose.add_argument('output', type=Path)

    for action in ('image-queries', 'image-admission', 'provider-probe'):
        phase = commands.add_parser(action)

        phase.add_argument('rendered', type=Path)

        if action == 'image-queries':
            phase.add_argument('revision')
        else:
            phase.add_argument('images', type=Path)

        phase.add_argument('output', type=Path)

    args = parser.parse_args()

    if args.action == 'compose':
        write_argv(args.output, compose_argv(args.root, args.deployment))

        return

    rendered = json.loads(args.rendered.read_text())

    if args.action == 'image-queries':
        capture_image_queries(ROOT, rendered, args.revision, args.output)

        return

    images = [json.loads(line) for line in args.images.read_text().splitlines()]

    if args.action == 'image-admission':
        admit_images(rendered, images, args.output)
    else:
        config_probe(rendered, images, args.output)


if __name__ == '__main__':
    main()
