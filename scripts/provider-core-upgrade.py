#!/usr/bin/env python3
"""Import an issued SDK bundle; never resolve dependencies or rebuild its files."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile


def upgrade(root, artifacts, version, record_sha256):
    """Wait for existing image users, then import under their checkout lock."""
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('SDK import is waiting for current image work to release the checkout; '
                  'no release inputs have changed.', file=sys.stderr)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        _upgrade(root, artifacts, version, record_sha256)
    finally:
        os.close(descriptor)


def _upgrade(root, artifacts, version, record_sha256):
    """Stage complete inputs, then publish the runtime pin last.

    A failed preflight leaves the checkout untouched. An interrupted publication
    can be retried from the same bundle; normal builds reject the mixed pins in
    the meantime. This operation does not commit, build images or restart work.
    """
    if re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', version) is None:
        raise ValueError('Select an explicit X.Y.Z SDK version.')
    if re.fullmatch(r'[0-9a-f]{64}', record_sha256) is None:
        raise ValueError('Supply the published release record SHA-256.')
    root, artifacts = Path(root), Path(artifacts)
    prefix = f'provider_core-{version}'
    raw_record = (artifacts / f'{prefix}-release.json').read_bytes()
    if hashlib.sha256(raw_record).hexdigest() != record_sha256:
        raise ValueError('The release record differs from its selected SHA-256.')
    record = json.loads(raw_record)
    names = {
        'wheel_sha256': f'{prefix}-py3-none-any.whl',
        'install_lock_sha256': f'{prefix}-install.lock',
        'native_install_lock_sha256': f'{prefix}-native-install.lock',
        'acquisition_bundle_sha256': f'acquisition-owner-{version}.tar.gz',
    }
    captured = {name: (artifacts / name).read_bytes() for name in names.values()}
    for name, content in captured.items():
        if hashlib.sha256(content).hexdigest() != record['files'][name]:
            raise ValueError(f'Released artifact {name} differs from the issuer record.')
    pin = {'version': version, 'source_revision': record['source_revision'],
           **{field: record['files'][name] for field, name in names.items()}}
    helper = runpy.run_path(str(root / 'scripts/acquisition-bootstrap.py'))
    entries = helper['inventory'](record)
    # Refuse output links before any staging or writes. The old release record
    # remains the authority for removing files retired by the new bootstrap.
    outputs = [Path('provider-core-install.lock'), Path('provider-core-native-install.lock'),
               Path('dependencies/provider-core-release.json'), Path('provider-core-release.json')]
    outputs.extend(Path('bootstrap/acquisition') / name for name in entries)
    for relative in outputs:
        for part in (relative, *relative.parents):
            if (root / part).is_symlink():
                raise ValueError('An SDK destination is a symlink; no release files were changed.')
    old_record = json.loads((root / 'dependencies/provider-core-release.json').read_bytes())
    previous = helper['inventory'](old_record)
    snapshot = root / 'bootstrap/acquisition'
    existing = helper['snapshot_files'](snapshot)
    if existing - (set(previous) | set(entries)):
        raise ValueError('The acquisition snapshot contains unowned files; retain them outside the released snapshot.')
    with tempfile.TemporaryDirectory(prefix='.provider-core-upgrade-', dir=root) as temporary:
        staged = Path(temporary)
        (staged / 'scripts').mkdir()
        (staged / 'dependencies').mkdir()
        (staged / 'artifacts').mkdir()
        shutil.copyfile(root / 'scripts/acquisition-bootstrap.py', staged / 'scripts/acquisition-bootstrap.py')
        (staged / 'provider-core-release.json').write_text(json.dumps(pin, indent=2) + '\n', encoding='utf-8')
        (staged / 'dependencies/provider-core-release.json').write_bytes(raw_record)
        for name, content in captured.items():
            (staged / 'artifacts' / name).write_bytes(content)
        checked = subprocess.run(
            [sys.executable, '-B', str(staged / 'scripts/acquisition-bootstrap.py'),
             '--archive', str(staged / 'artifacts' / names['acquisition_bundle_sha256'])],
            capture_output=True, text=True, check=False,
        )
        if checked.returncode != 0:
            raise ValueError('The issued acquisition archive failed the existing bootstrap check. '
                             + checked.stderr.strip())
        (staged / 'provider-core-install.lock').write_bytes(captured[names['install_lock_sha256']])
        (staged / 'provider-core-native-install.lock').write_bytes(captured[names['native_install_lock_sha256']])
        # Do not publish the new root pin until its complete bootstrap, record
        # and both installation profiles are present. Repeating this write set
        # repairs an interrupted import without a new recovery registry.
        for relative in outputs[4:]:
            destination = root / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged / relative, destination)
        for name in sorted(existing - set(entries)):
            (snapshot / name).unlink()
        helper['verify_snapshot'](snapshot, entries)
        for relative in outputs[:4]:
            os.replace(staged / relative, root / relative)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifacts', required=True, type=Path,
                        help='the issued bundle artifacts/ directory, not its enclosing log directory')
    parser.add_argument('--version', required=True)
    parser.add_argument('--record-sha256', required=True, help='published SHA-256 of provider_core-X.Y.Z-release.json')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    try:
        upgrade(root, args.artifacts, args.version, args.record_sha256)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'Cannot complete SDK import: {error} '
              'Keep the bundle and rerun the same command after correcting the input or local I/O. '
              'A failed file replacement may leave a partial import; no deployment was changed.', file=sys.stderr)
        return 2
    print(f'Imported provider-core {args.version}: exact issuer record, both locks and acquisition bootstrap. '
          'Review and commit the source changes before building. No deployment was changed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
