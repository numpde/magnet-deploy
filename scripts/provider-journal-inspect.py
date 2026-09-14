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


def docker(arguments):
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(['docker', *arguments], stdout=output, stderr=subprocess.PIPE, timeout=60)
        if result.returncode:
            raise ValueError('Docker could not complete journal inspection; preserve the retained volume')
        output.seek(0)
        raw = output.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError('Docker inspection output exceeds its bound')
    return raw


def inspect(repository, project, deployment, image):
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
    token = uuid.uuid4().hex
    name = 'magnet-journal-inspection-' + token
    try:
        raw = docker(['run', '--rm', '--name', name, '--label', 'io.magnet.inspection=' + token,
            '--pull=never', '--network=none', '--read-only', '--user=65532:65532',
            '--cap-drop=ALL', '--security-opt=no-new-privileges:true', '--pids-limit=32', '--memory=128m',
            '--memory-swap=128m', '--log-driver=none', '--mount',
            f'type=volume,src={volume_name},dst=/var/lib/magnet-provider/terminal,readonly',
            '--entrypoint=python', image, '-B', '-m', 'magnet_provider.journal_inspect'])
    except (Exception, KeyboardInterrupt) as original:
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
                f'Inspection failed ({type(original).__name__}: {original}); cleanup unconfirmed '
                f'({type(cleanup).__name__}: {cleanup}). Reader name={name}, '
                f'label=io.magnet.inspection={token}. Provider operator must inspect this reader, '
                'verify its exact name and label, and remove only the verified container ID before '
                'retrying inspection or restarting the provider. Preserve the retained volume.'
            ) from original
        raise
    spec = importlib.util.spec_from_file_location('magnet_inspection_document', repository / 'magnet_provider/inspection_document.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.parse_inspection_document(raw)
    return raw


def main():
    try:
        if len(sys.argv) != 5:
            raise ValueError('Use make provider/deployment/journal/inspect DEPLOYMENT=<name>')
        sys.stdout.buffer.write(inspect(Path(sys.argv[1]), *sys.argv[2:]))
    except (ValueError, OSError, UnicodeError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(f'Cannot inspect retained terminal work: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
