#!/usr/bin/env python3
"""Check or refresh the SDK proxy files needed before wheel acquisition."""

import argparse
import hashlib
import io
import json
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / 'provider-core-release.json'
RECORD = ROOT / 'dependencies/provider-core-release.json'
SNAPSHOT = ROOT / 'bootstrap/provider_core'
MEMBERS = ('__init__.py', 'container_guard.py', 'bound_http_proxy.py')


def verify_source(name, data, record):
    expected = record['source_files'][f'src/provider_core/{name}']
    if len(data) != expected['size'] or hashlib.sha256(data).hexdigest() != expected['sha256']:
        raise ValueError(f'Cannot verify proxy bootstrap: {name} differs from the SDK release record.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wheel', type=Path, help='refresh from the pinned SDK release wheel')
    args = parser.parse_args()
    pin = json.loads(PIN.read_text())
    record = json.loads(RECORD.read_text())
    wheel_name = f"provider_core-{pin['version']}-py3-none-any.whl"
    if (record['source_revision'] != pin['source_revision']
            or record['files'].get(wheel_name) != pin['wheel_sha256']):
        raise ValueError('Cannot verify proxy bootstrap: the SDK release record differs from the runtime pin.')
    if SNAPSHOT.parent.is_symlink() or SNAPSHOT.is_symlink() or (SNAPSHOT.exists() and not SNAPSHOT.is_dir()):
        raise ValueError('Cannot use proxy bootstrap: its directory must not be a symlink.')
    if SNAPSHOT.exists() and {path.name for path in SNAPSHOT.iterdir()} - set(MEMBERS):
        raise ValueError('Cannot use proxy bootstrap: its directory contains files outside the SDK snapshot.')
    if args.wheel:
        wheel = args.wheel.read_bytes()
        if args.wheel.name != wheel_name or hashlib.sha256(wheel).hexdigest() != pin['wheel_sha256']:
            raise ValueError('Cannot refresh proxy bootstrap: the wheel does not match the pinned SDK release.')
        with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
            names = archive.namelist()
            sources = {}
            for name in MEMBERS:
                member = f'provider_core/{name}'
                if names.count(member) != 1:
                    raise ValueError(f'Cannot refresh proxy bootstrap: the wheel must contain exactly one {member}.')
                sources[name] = archive.read(member)
                verify_source(name, sources[name], record)
        SNAPSHOT.mkdir(parents=True, exist_ok=True)
        for name in MEMBERS:
            target = SNAPSHOT / name
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise ValueError(f'Cannot refresh proxy bootstrap: {name} is not a regular file.')
        for name, source in sources.items():
            (SNAPSHOT / name).write_bytes(source)
    else:
        if not SNAPSHOT.is_dir() or {path.name for path in SNAPSHOT.iterdir()} != set(MEMBERS):
            raise ValueError('Cannot verify proxy bootstrap: the three SDK files are required.')
        for name in MEMBERS:
            path = SNAPSHOT / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f'Cannot verify proxy bootstrap: {name} is not a regular file.')
            verify_source(name, path.read_bytes(), record)


if __name__ == '__main__':
    main()
