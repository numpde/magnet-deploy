"""Run Magnet deployments with the shared Compose lifecycle."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from make.image_profiles import PROFILES, RUNNER_TARGET

ROOT = Path(__file__).resolve().parents[1]


class Runtime:
    def __init__(self, host, deployment):
        if not host:
            raise ValueError('Select a local Docker host socket explicitly for runtime operations')

        self.environment = {key: value for (key, value) in os.environ.items() if not key.startswith(('COMPOSE_', 'BUILDX_')) and (key not in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'))}
        self.docker = ['docker', '--host', host]
        self.deployment = deployment
        self.directory = ROOT / 'deployments' / deployment

        if deployment and (not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) or not self.directory.is_dir()):
            raise ValueError(f'Cannot select DEPLOYMENT={deployment!r}: choose an existing deployments directory')

    def run(self, command, **kwargs):
        try:
            return subprocess.run(command, cwd=ROOT, env=self.environment, check=True, **kwargs)
        except subprocess.CalledProcessError as error:
            if error.stderr:
                print(error.stderr, file=sys.stderr, end='')

            raise

    def compose(self):
        if not self.deployment:
            raise ValueError('Select DEPLOYMENT explicitly for Compose operations')

        command = self.docker + ['compose', '--project-directory', str(ROOT), '--env-file', '/dev/null', '-f', str(ROOT / 'compose/inference.yaml'), '-f', str(self.directory / 'compose.yaml')]

        command += ['-f', str(ROOT / 'compose/provider.yaml'), '-f', str(self.directory / 'provider.yaml')]

        return command

    def config(self):
        return json.loads(self.run(self.compose() + ['config', '--format', 'json'], capture_output=True, text=True).stdout)

    def containers(self, plan):
        identifiers = self.run(self.compose() + ['ps', '--all', '--quiet'], capture_output=True, text=True).stdout.split()
        if not identifiers:
            return []
        containers = json.loads(self.run(self.docker + ['container', 'inspect', *identifiers], capture_output=True, text=True).stdout)
        for container in containers:
            labels = container['Config']['Labels']
            if labels.get('com.docker.compose.project.working_dir') != str(ROOT) or labels.get('com.docker.compose.project') != plan['name']:
                raise ValueError(f'Cannot change {plan["name"]!r}: container {container["Id"]} belongs to another checkout or project')
        return containers

    @contextmanager
    def lifecycle(self):
        # Share the existing image owner's directory lease. Builders take it
        # shared; this exclusive lease keeps inspected tags stable through up.
        descriptor = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('Cannot change Magnet: image build, deployment or retirement is active; retry after it finishes') from error
            yield
        finally:
            os.close(descriptor)

    def up(self):
        with self.lifecycle():
            self._up()

    def _up(self):
        plan = self.config()
        command = self.compose()
        containers = self.containers(plan)
        providers = [container['Id'] for container in containers if container['Config']['Labels'].get('com.docker.compose.service') == 'provider']
        if len(providers) > 1:
            raise ValueError('Cannot replace the workers: more than one provider owns the selected deployment')
        if not providers and containers:
            raise RuntimeError('Cannot replace workers: the provider is absent, so SDK retirement is unconfirmed; inspect the retained services')
        # The selected image admits configuration, signer and interpreter files
        # before the incumbent provider receives a stop request.
        roles = ('provider', *plan['services']['provider']['depends_on'])
        images = {plan['services'][role]['image']: plan['services'][role]['platform'] for role in roles}
        inspected = json.loads(self.run(self.docker + ['image', 'inspect', *images], capture_output=True, text=True).stdout)
        # Source queries must use this checkout, never caller Git overrides.
        source_query = ['env', *('--unset=' + key for key in self.environment if key.startswith('GIT_'))]
        revision = self.run(source_query + ['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
        profiles = {f'magnet-deploy/{profile}:local': profile for profile in PROFILES}
        for (reference, platform), image in zip(images.items(), inspected, strict=True):
            if reference not in profiles:
                raise ValueError(f'Cannot start Magnet: {reference!r} is not a maintained image profile')
            labels = image['Config']['Labels']
            role, selection = PROFILES[profiles[reference]]
            coordinates = [selection] if role == 'provider' else [selection, RUNNER_TARGET]
            input_id = self.run(source_query + ['bash', str(ROOT / 'scripts/image-build-inputs.sh'), 'id', role, revision, platform, *coordinates], capture_output=True, text=True).stdout.strip()
            if labels is None or labels.get('io.magnet.image.input-id') != input_id or labels.get('io.magnet.image.role') != role:
                raise ValueError(f'Cannot start Magnet: {reference!r} does not match its committed source/profile inputs; rebuild PROFILE={profiles[reference]} with make build')
        # The admitted parent image declares the native contracts it actually
        # uses. Compare those declarations with the selected native images.
        labels_by_image = {reference: image['Config']['Labels'] for reference, image in zip(images, inspected, strict=True)}
        inventory = json.loads(labels_by_image[plan['services']['provider']['image']]['io.magnet.provider.contract-inventory.v2'])
        contracts = {item['runner_ref']: item['runner_contract_id'] for item in inventory['implementations']}
        selected_refs = set()
        for reference in labels_by_image:
            role, selection = PROFILES[profiles[reference]]
            if role == 'runner':
                selected_refs.add(selection)
        if selected_refs != set(contracts):
            raise ValueError('Cannot start Magnet: selected runner profiles do not cover the native contracts declared by the provider image')
        for reference, labels in labels_by_image.items():
            role, selection = PROFILES[profiles[reference]]
            if role == 'runner':
                expected = {'io.magnet.runner.ref': selection, 'io.magnet.runner.contract-id': contracts[selection], 'io.magnet.runner.target': RUNNER_TARGET}
                if any(labels.get(key) != value for key, value in expected.items()):
                    raise ValueError(f'Cannot start Magnet: {reference!r} does not provide the native contract required by its selected parent image')
        self.run(command + ['run', '--rm', '--no-deps', '-T', 'provider', 'check-api', plan['services']['provider']['command'][1]])
        if providers:
            provider = providers[0]
            self.run(self.docker + ['stop', '--signal', 'SIGTERM', '--timeout', '-1', provider])
            state = json.loads(self.run(self.docker + ['container', 'inspect', '--format', '{{json .State}}', provider], capture_output=True, text=True).stdout)
            if state['Running'] or state['ExitCode'] != 0:
                raise RuntimeError(f'Cannot replace the workers: provider {provider} did not confirm SDK retirement; {state["ExitCode"]=}')
        try:
            self.run(command + ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '150'])
        except subprocess.CalledProcessError as error:
            error.add_note('Startup did not confirm readiness. The old provider may already be retired and replacement services may exist. Use make status and make logs with the same DEPLOYMENT/DOCKER_CONTEXT; preserve volumes and resolve the reported failure before retrying up. No rollback was attempted.')
            raise

    def down(self):
        with self.lifecycle():
            self._down()

    def _down(self):
        command = self.compose()
        containers = self.containers(self.config())
        providers = [container['Id'] for container in containers if container['Config']['Labels'].get('com.docker.compose.service') == 'provider']
        if len(providers) > 1:
            raise ValueError('Cannot stop Magnet: more than one provider owns the selected deployment')
        if not providers and containers:
            raise RuntimeError('Cannot stop Magnet workers: the provider is absent, so SDK retirement is unconfirmed; inspect the retained services')
        for provider in providers:
            self.run(self.docker + ['stop', '--signal', 'SIGTERM', '--timeout', '-1', provider])
            state = json.loads(self.run(self.docker + ['container', 'inspect', '--format', '{{json .State}}', provider], capture_output=True, text=True).stdout)
            if state['Running'] or state['ExitCode'] != 0:
                raise RuntimeError(f'Cannot stop workers: provider {provider} did not confirm SDK retirement; {state["ExitCode"]=}')
        self.run(command + ['down'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('up', 'down', 'config', 'status', 'logs'))
    parser.add_argument('--host', required=True)
    parser.add_argument('--deployment', required=True)
    options = parser.parse_args()
    runtime = Runtime(options.host, options.deployment)
    if options.action == 'config':
        print(json.dumps(runtime.config(), indent=2))
    elif options.action == 'status':
        runtime.run(runtime.compose() + ['ps', '--all'])
    elif options.action == 'logs':
        runtime.run(runtime.compose() + ['logs', '--follow', '--tail', '100'])
    else:
        getattr(runtime, options.action)()


if __name__ == '__main__':
    main()
