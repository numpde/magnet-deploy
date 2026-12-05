"""Bind published Magnet images to the product's installed native contracts."""

import argparse
import json
import re
from pathlib import Path
from typing import Any

from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv
from make.bootstrap.acquisition.tools.work import latest_output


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
    """The selected provider names its actual native dependencies."""
    deployed_services = rendered_deployment['services']

    return {
        service_name: deployed_services[service_name]
        for service_name in ('provider', *deployed_services['provider'].get('depends_on', {}))
    }


def select_images(
    *,
    repository_root: Path,
    rendered_deployment: dict[str, Any],
    image_declarations: dict[str, Any],
    engine_endpoint: str,
    captured_inputs: Path,
) -> None:
    """Select immutable published outputs through the common build authority."""

    declared_profiles = {
        service_declaration['image']: profile_name
        for (profile_name, service_declaration) in image_declarations['services'].items()
    }

    selected_outputs = {}

    for (service_name, service_declaration) in selected_services(rendered_deployment).items():
        profile_name = declared_profiles[service_declaration['image']]
        (_, build_record) = latest_output(repository_root, 'build', engine_endpoint, profile_name)
        published_images = build_record['images']

        if not (len(published_images) == 1):
            raise ValueError(f'Cannot start Magnet: {profile_name=} must publish exactly one image')

        selected_outputs[service_name] = published_images[0]['id']

    (captured_inputs / 'selected-images.json').write_text(json.dumps(selected_outputs))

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
    selected_outputs = json.loads((captured_inputs / 'selected-images.json').read_text())

    for (service_name, inspected_image) in zip(selected_outputs, inspected_images, strict=True):
        if not (inspected_image['id'] == selected_outputs[service_name]):
            raise ValueError(f'Cannot start Magnet: {service_name=} does not match its published build output')

        service_configuration = rendered_deployment['services'][service_name]
        file_mounts = [binding for binding in service_configuration.get('volumes', []) if binding['type'] == 'bind']

        if service_name == 'provider':
            service_probe(
                rendered_deployment,
                service_name,
                inspected_image,
                captured_inputs / 'config',
                ['validate-startup', service_configuration['command'][1]],
                file_mounts,
            )

            service_probe(
                rendered_deployment,
                service_name,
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
                service_name,
                inspected_image,
                captured_inputs / service_name,
                ['-c', identity_program],
                [],
                entrypoint='python',
            )

    write_argv(
        captured_inputs / 'runners.argv',
        [
            service_name
            for service_name in selected_outputs
            if service_name != 'provider'
        ],
    )


def admit_contracts(*, captured_inputs: Path, operation_logs: Path) -> None:
    """Require exactly the native contracts supplied by the installed product."""
    parent_inventory = json.loads((operation_logs / 'contracts.stdout').read_text())

    expected_contracts = {
        implementation['runner_ref']: implementation['runner_contract_id']
        for implementation in parent_inventory['implementations']
        if 'runner_ref' in implementation
    }

    selected_outputs = json.loads((captured_inputs / 'selected-images.json').read_text())
    native_contracts = {}

    for service_name in selected_outputs:
        if service_name != 'provider':
            native_identity = json.loads((operation_logs / f'{service_name}.stdout').read_text())
            native_contracts[native_identity['runner_ref']] = native_identity['runner_contract_id']

    if not (native_contracts == expected_contracts):
        raise ValueError('Cannot start Magnet: selected native images do not cover the contracts declared by the installed provider product')


def main() -> None:
    """Project the fixed domain phases used by the common deployment owner."""
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument('phase', choices=('compose', 'select', 'probes', 'contracts'))
    argument_parser.add_argument('arguments', nargs='+')
    command_options = argument_parser.parse_args()
    phase_arguments = command_options.arguments

    if command_options.phase == 'compose':
        (repository_directory, deployment_name, output_path) = phase_arguments

        write_argv(Path(output_path), compose_argv(Path(repository_directory), deployment_name))
    elif command_options.phase == 'select':
        (repository_directory, deployment_path, declarations_path, engine_endpoint, inputs_path) = phase_arguments

        select_images(
            repository_root=Path(repository_directory),
            rendered_deployment=json.loads(Path(deployment_path).read_text()),
            image_declarations=json.loads(Path(declarations_path).read_text()),
            engine_endpoint=engine_endpoint,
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
        (inputs_path, logs_path) = phase_arguments

        admit_contracts(captured_inputs=Path(inputs_path), operation_logs=Path(logs_path))


if __name__ == '__main__':
    main()
