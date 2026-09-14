#!/usr/bin/env python3
"""Admit one stopped deployment's existing outbox and run its offline reader."""
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid


class DockerJournalFailure(ValueError):
    def __init__(self, raw):
        super().__init__('Journal command did not confirm archival')
        self.raw = raw


def docker(arguments):
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(['docker', *arguments], stdout=output, stderr=subprocess.PIPE, timeout=60)
        output.seek(0)
        raw = output.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('Docker inspection output exceeds its bound')
    if result.returncode:
        if arguments[0] == 'run' and 'journal-archive-closed' in arguments:
            raise DockerJournalFailure(raw)
        raise ValueError('Docker could not complete journal operation; preserve the retained volume')
    return raw


def inspect(repository, project, deployment, image, *, archive=None, authority=(), maximum_shutdown_drain_seconds=None):
    volume_name = project + '_terminal-outbox'
    volumes = json.loads(docker(['volume', 'inspect', volume_name]))
    expected = {'com.docker.compose.project': project, 'com.docker.compose.volume': 'terminal-outbox', 'io.magnet.deployment': deployment}
    if (type(volumes) is not list or len(volumes) != 1 or type(volumes[0]) is not dict
            or volumes[0].get('Name') != volume_name or type(volumes[0].get('Labels')) is not dict
            or any(volumes[0]['Labels'].get(key) != value for key, value in expected.items())):
        raise ValueError('Terminal outbox volume ownership is foreign or malformed')
    ids = set()
    for selector in ('label=com.docker.compose.project=' + project, 'volume=' + volume_name):
        rows = docker(['ps', '-a', '--no-trunc', '--filter', selector, '--format', '{{.ID}}']).decode('ascii').splitlines()
        if any(re.fullmatch('[0-9a-f]{64}', row) is None for row in rows):
            raise ValueError('Docker container inventory is malformed')
        ids.update(rows)
    if ids:
        containers = json.loads(docker(['inspect', *sorted(ids)]))
        if type(containers) is not list or len(containers) != len(ids):
            raise ValueError('Docker container inspection is incomplete')
        observed = set()
        for container in containers:
            if type(container) is not dict or container.get('Id') not in ids or container['Id'] in observed:
                raise ValueError('Docker container inspection is malformed')
            observed.add(container['Id'])
            config, state = container.get('Config'), container.get('State')
            labels = config.get('Labels') if type(config) is dict else None
            if (type(labels) is not dict or labels.get('com.docker.compose.project') != project
                    or labels.get('com.docker.compose.project.working_dir') != str(repository)
                    or labels.get('io.magnet.deployment') != deployment
                    or labels.get('com.docker.compose.oneoff') != 'False'):
                raise ValueError('Terminal inspection found a foreign container attachment or project member')
            if type(state) is not dict or state.get('Running') is not False or state.get('Status') not in ('exited', 'dead', 'created'):
                raise ValueError(f'Stop the deployment before inspection: make provider/deployment/down DEPLOYMENT={deployment}')
    mounts = [f'type=volume,src={volume_name},dst=/var/lib/magnet-provider/terminal' + ('' if archive is not None else ',readonly')]
    if archive is not None:
        if len(archive) != 4 or len(authority) != 3 or maximum_shutdown_drain_seconds is None:
            raise ValueError('Archive selection and API authority are incomplete')
        destinations = ('/run/config/magnet-provider/provider.toml',
            '/run/secrets/magnet-provider/provider.signing.private.json',
            '/run/config/magnet-provider/server-a-ca.crt')
        for source, destination in zip(authority, destinations):
            if source:
                if ',' in source or any(ord(c) < 32 for c in source):
                    raise ValueError('Invalid API authority mount path')
                mounts.append(f'type=bind,src={source},dst={destination},readonly')
    spec = importlib.util.spec_from_file_location('magnet_inspection_document', repository / 'magnet_provider/inspection_document.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    token = uuid.uuid4().hex
    name = 'magnet-journal-inspection-' + token
    try:
        run = ['run', '--rm', '--name', name, '--label', 'io.magnet.inspection=' + token,
            '--pull=never', '--read-only', '--user=65532:65532',
            '--cap-drop=ALL', '--security-opt=no-new-privileges:true', '--pids-limit=32', '--memory=128m',
             '--memory-swap=128m', '--log-driver=none']
        for mount in mounts:
            run.extend(['--mount', mount])
        if archive is None:
            run.extend(['--network=none', '--entrypoint=python', image, '-B', '-m', 'magnet_provider.journal_inspect'])
        else:
            # Match the deployment's localhost API route (compose/provider-localhost.yml).
            run.extend(['--add-host=nmr.localhost:host-gateway', '--entrypoint=magnet-provider-product', image, 'journal-archive-closed',
                '--maximum-shutdown-drain-seconds=' + str(maximum_shutdown_drain_seconds)])
            for field, value in zip(('provider-attempt-key', 'execution-attempt-ref', 'record-digest', 'reason'), archive):
                run.append('--' + field + '=' + value)
        raw = docker(run)
    except (Exception, KeyboardInterrupt) as original:
        diagnostic = str(original)
        owned_failure = archive is not None and isinstance(original, DockerJournalFailure)
        if owned_failure:
            try:
                failure = module.parse_inspection_document(original.raw, failure=True)
                diagnostic = failure['error'] + ' ' + failure['next_action']
            except ValueError:
                diagnostic = 'Invalid archival failure output; the original archival cause could not be verified.'
        # A killed Docker CLI does not prove its container stopped. Remove only
        # this invocation's independently verified, uniquely labelled reader.
        try:
            matches = docker(['ps', '-a', '--no-trunc', '--filter', 'name=^/' + name + '$', '--format', '{{.ID}}']).decode('ascii').splitlines()
            if matches:
                if len(matches) != 1 or re.fullmatch('[0-9a-f]{64}', matches[0]) is None:
                    raise ValueError('Cleanup container inventory is malformed')
                identifier = matches[0]
                records = json.loads(docker(['inspect', identifier]))
                if type(records) is not list or len(records) != 1 or type(records[0]) is not dict:
                    raise ValueError('Cleanup container inspection is malformed')
                record = records[0]
                config = record.get('Config')
                labels = config.get('Labels') if type(config) is dict else None
                if (record.get('Id') != identifier or record.get('Name') != '/' + name
                        or type(labels) is not dict or labels.get('io.magnet.inspection') != token):
                    raise ValueError('Cleanup container ownership does not match this reader')
                docker(['rm', '-f', identifier])
        except (Exception, KeyboardInterrupt) as cleanup:
            raise ValueError(
                f'Inspection failed ({type(original).__name__}: {diagnostic}); cleanup unconfirmed '
                f'({type(cleanup).__name__}: {cleanup}). Reader name={name}, '
                f'label=io.magnet.inspection={token}. Provider operator must inspect this reader, '
                'verify its exact name and label, and remove only the verified container ID before '
                'retrying inspection or restarting the provider. Preserve the retained volume.'
            ) from original
        if owned_failure:
            raise ValueError(diagnostic) from original
        raise
    document = module.parse_inspection_document(raw, archive=archive is not None)
    if archive is not None and any(document[field] != value for field, value in zip(
            ('archive_key', 'execution_attempt_ref', 'record_digest'), archive[:3])):
        raise ValueError('Archive output does not match selected obligation; preserve the outbox and inspect')
    return raw


def main():
    try:
        if len(sys.argv) not in (5, 13):
            raise ValueError('Use make provider/deployment/journal/inspect DEPLOYMENT=<name>')
        options = {} if len(sys.argv) == 5 else {'archive': sys.argv[5:9], 'authority': sys.argv[9:12], 'maximum_shutdown_drain_seconds': sys.argv[12]}
        sys.stdout.buffer.write(inspect(Path(sys.argv[1]), *sys.argv[2:5], **options))
    except (ValueError, OSError, UnicodeError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(f'Cannot confirm journal operation: {error}. Preserve retained work; archive state may be uncertain. Inspect before retrying the same selection or restarting.', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
