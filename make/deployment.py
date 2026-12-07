"""Bind published Magnet images to the product's installed native contracts."""

import argparse
import json
import re
from pathlib import Path
from typing import Any

from hub.deployment import service_probe, write_argv


def compose_argv(repository_root: Path, deployment_name: str) -> list[str]:
    """Select the actual deployment topology and its provider policy."""
    deployment_directory = repository_root / 'deployments' / deployment_name

    if not ((re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment_name) is not None) and deployment_directory.is_dir()):
        raise ValueError(f'Cannot select {deployment_name=}: choose an existing deployment')

    return [
        'compose',
        '--project-directory',
        str(repository_root),
        '--env-file',
        '/dev/null',
        '-f',
        str(repository_root / 'compose/inference.yaml'),
        '-f',
        str(deployment_directory / 'compose.yaml'),
        '-f',
        str(repository_root / 'compose/provider.yaml'),
        '-f',
        str(deployment_directory / 'provider.yaml'),
    ]


def selected_services(rendered_deployment: dict[str, Any]) -> dict[str, Any]:
    """Derive native roles from the selected provider's actual dependencies."""
    deployed_services = rendered_deployment['services']

    return {
        product_role: deployed_services[product_role]
        for product_role in ('provider', *deployed_services['provider'].get('depends_on', {}))
    }


def image_arguments(
    rendered_deployment: dict[str, Any],
    captured_inputs: Path,
) -> None:
    """Request inspections in product order; the shared owner binds image IDs."""

    write_argv(
        captured_inputs / 'images.argv',
        [
            service_configuration['image']
            for service_configuration in selected_services(rendered_deployment).values()
        ],
    )


def prepare_probes(
    rendered_deployment: dict[str, Any],
    inspected_images: list[dict[str, Any]],
    captured_inputs: Path
) -> None:
    """Probe installed product/native facts without borrowing session volumes."""
    admitted_services = json.loads((captured_inputs / 'image-selection/deployment.json').read_text())['services']

    for (product_role, inspected_image) in zip(selected_services(rendered_deployment), inspected_images, strict=True):
        if not (inspected_image['id'] == admitted_services[product_role]['image']):
            raise ValueError(f'Cannot start Magnet: inspected {product_role} image differs from this deployment\'s admitted image')

        service_configuration = rendered_deployment['services'][product_role]

        file_mounts = [
            file_grant
            for file_grant in service_configuration.get('volumes', [])
            if file_grant['type'] == 'bind'
        ]

        if product_role == 'provider':
            service_probe(
                rendered_deployment,
                product_role,
                inspected_image,
                captured_inputs / 'config',
                ['validate-startup', service_configuration['command'][1]],
                file_mounts,
            )

            service_probe(
                rendered_deployment,
                product_role,
                inspected_image,
                captured_inputs / 'contracts',
                ['contract-inventory'],
                [],
            )
        else:
            # The installed model identity is the protocol owner; image labels
            # and host copies do not independently declare the same contract.
            identity_program = (
                'import importlib,json,pathlib; '
                'identities=list(pathlib.Path(".").glob("magnet_runner_contracts/runner_*/identity.py")); '
                'assert len(identities)==1; '
                'identity=importlib.import_module(".".join(identities[0].with_suffix("").parts)); '
                'print(json.dumps({"runner_ref":identity.RUNNER_REF,"runner_contract_id":identity.RUNNER_CONTRACT_ID}))'
            )

            service_probe(
                rendered_deployment,
                product_role,
                inspected_image,
                captured_inputs / product_role,
                ['-c', identity_program],
                [],
                entrypoint='python',
            )

    write_argv(
        captured_inputs / 'runners.argv',
        [
            product_role
            for product_role in selected_services(rendered_deployment)
            if product_role != 'provider'
        ],
    )


def admit_contracts(*, rendered_deployment: dict[str, Any], operation_logs: Path) -> None:
    """Require exactly the native contracts supplied by the installed product."""
    parent_inventory = json.loads((operation_logs / 'contracts.stdout').read_text())

    expected_contracts = {
        native_implementation['runner_ref']: native_implementation['runner_contract_id']
        for native_implementation in parent_inventory['implementations']
        if 'runner_ref' in native_implementation
    }

    native_contracts = {}

    for product_role in selected_services(rendered_deployment):
        if product_role != 'provider':
            native_identity = json.loads((operation_logs / f'{product_role}.stdout').read_text())
            native_contracts[native_identity['runner_ref']] = native_identity['runner_contract_id']

    if not (native_contracts == expected_contracts):
        raise ValueError('Cannot start Magnet: selected native images do not cover the contracts declared by the installed provider product')


def main() -> None:
    """Project the fixed domain phases used by the common deployment owner."""
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument('phase', choices=('compose', 'images', 'probes', 'contracts'))
    argument_parser.add_argument('arguments', nargs='+')
    command_options = argument_parser.parse_args()
    phase_arguments = command_options.arguments

    if command_options.phase == 'compose':
        (repository_directory, deployment_name, output_path) = phase_arguments

        write_argv(Path(output_path), compose_argv(Path(repository_directory), deployment_name))
    elif command_options.phase == 'images':
        (deployment_path, inputs_path) = phase_arguments

        image_arguments(
            rendered_deployment=json.loads(Path(deployment_path).read_text()),
            captured_inputs=Path(inputs_path),
        )
    elif command_options.phase == 'probes':
        (deployment_path, images_path, inputs_path) = phase_arguments

        prepare_probes(
            json.loads(Path(deployment_path).read_text()),
            [
                json.loads(image_line)
                for image_line in Path(images_path).read_text().splitlines()
            ],
            Path(inputs_path),
        )
    else:
        (deployment_path, logs_path) = phase_arguments

        admit_contracts(
            rendered_deployment=json.loads(Path(deployment_path).read_text()),
            operation_logs=Path(logs_path)
        )


if __name__ == '__main__':
    main()
