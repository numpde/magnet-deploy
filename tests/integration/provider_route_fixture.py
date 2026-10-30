"""Render a disposable proof's API route from its observed fixture network."""

import argparse
import json
import os
from pathlib import Path
import tomllib

import tomli_w
from provider_core.deployment_binding import parse_deployment_bindings
from provider_core.deployment_route import NamedRouteVolume, render_api_route


def prepare_route(policy_path, policy_output, compose_output, *, network_id, fixture_ip, image, project):
    """Project only the test fixture's identity and an observed local network."""
    policy = tomllib.loads(policy_path.read_text(encoding='utf-8'))
    server, identity, delivery = policy['server_a'], policy['signing_identity'], policy['delivery']
    binding_document = {
        'project': 'provider-proof', 'uid': 65532, 'gid': delivery['socket_group_id'],
        'request_seconds': 1, 'retry_initial_seconds': 1, 'retry_max_seconds': 1,
        'limits': {'provider_items': 1, 'provider_bytes': 4096, 'total_items': 1, 'total_bytes': 4096},
        'bindings': [{
            'name': 'fixture', 'socket_path': delivery['socket_path'],
            'api': {
                'origin': server['origin'], 'profile': identity['profile'],
                'provider_ref': identity['provider_ref'], 'topology': server['topology'],
                'credential_file': '/run/secrets/magnet-provider/provider.signing.private.json',
                'exchange_seconds': server['http_io_timeout_seconds'],
                'retirement_seconds': server['retirement_seconds'],
            },
            'route': {'mode': 'local', 'interface': 'eth0', 'log_level': 'INFO',
                      'network_id': network_id, 'addresses': [f'fixture={fixture_ip}']},
        }],
    }
    binding = parse_deployment_bindings(tomli_w.dumps(binding_document).encode()).selected('fixture')
    projection = render_api_route(
        binding, image=image, interpreter='/usr/local/bin/python', namespace=project,
        uid=65532, gid=65532, storage=NamedRouteVolume(), input_sources={}, service_name='api',
    )
    server['proxy_socket'] = projection.client_socket
    compose = projection.compose
    for service in compose['services'].values():
        service['labels']['io.magnet.deployment'] = project
    for volume in compose['volumes'].values():
        volume.setdefault('labels', {})['io.magnet.deployment'] = project
    compose['services']['provider'] = {
        'volumes': [projection.client_mount], 'depends_on': projection.client_depends_on,
    }
    compose['services']['delivery'] = {
        'volumes': [projection.client_mount], 'depends_on': projection.client_depends_on,
    }
    policy_bytes = tomli_w.dumps(policy).encode('utf-8')
    compose_bytes = (json.dumps(compose, ensure_ascii=True) + '\n').encode('utf-8')
    for path, contents in ((policy_output, policy_bytes), (compose_output, compose_bytes)):
        with path.open('xb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(contents)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, required=True)
    parser.add_argument('--policy-output', type=Path, required=True)
    parser.add_argument('--compose-output', type=Path, required=True)
    for name in ('network-id', 'fixture-ip', 'image', 'project'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    prepare_route(args.policy, args.policy_output, args.compose_output,
                  network_id=args.network_id, fixture_ip=args.fixture_ip,
                  image=args.image, project=args.project)


if __name__ == '__main__':
    main()
