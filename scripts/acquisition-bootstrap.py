#!/usr/bin/env python3
"""Check or refresh the released acquisition owner before network use."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / 'provider-core-release.json'
RECORD = ROOT / 'dependencies/provider-core-release.json'
SNAPSHOT = ROOT / 'bootstrap/acquisition'


def inventory(record):
    entries = record['acquisition_source_files']
    if not isinstance(entries, dict) or not entries:
        raise ValueError('Cannot verify acquisition bootstrap: the release inventory is empty.')
    for name in entries:
        if not isinstance(name, str):
            raise ValueError('Cannot verify acquisition bootstrap: a release member path is invalid.')
        path = PurePosixPath(name)
        if not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix() != name:
            raise ValueError('Cannot verify acquisition bootstrap: a release member path is invalid.')
    return entries


def verify_bytes(name, data, entry):
    if len(data) != entry['size'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
        raise ValueError(f'Cannot verify acquisition bootstrap: {name} differs from the SDK release record.')


def raise_walk_error(error):
    raise error


def snapshot_files(snapshot):
    if snapshot.is_symlink() or not snapshot.is_dir():
        raise ValueError('Cannot verify acquisition bootstrap: the snapshot directory is missing or is a symlink.')
    actual = set()
    for current, directories, files in os.walk(snapshot, followlinks=False, onerror=raise_walk_error):
        parent = Path(current)
        for name in directories:
            if (parent / name).is_symlink():
                raise ValueError('Cannot verify acquisition bootstrap: a snapshot directory is a symlink.')
        for name in files:
            path = parent / name
            relative = path.relative_to(snapshot).as_posix()
            if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
                raise ValueError(f'Cannot verify acquisition bootstrap: {relative} is not a regular file.')
            actual.add(relative)
    return actual


def verify_snapshot(snapshot, entries):
    if snapshot_files(snapshot) != set(entries):
        raise ValueError('Cannot verify acquisition bootstrap: the snapshot files differ from the release inventory.')
    for name, entry in entries.items():
        path = snapshot / name
        verify_bytes(name, path.read_bytes(), entry)
        if path.stat().st_mode & 0o111 != entry['mode'] & 0o111:
            raise ValueError(f'Cannot verify acquisition bootstrap: {name} has the wrong executable bits.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, help='refresh from the pinned acquisition source archive')
    args = parser.parse_args()
    pin = json.loads(PIN.read_text())
    record = json.loads(RECORD.read_text())
    version = pin['version']
    wheel_name = f'provider_core-{version}-py3-none-any.whl'
    archive_name = f'acquisition-owner-{version}.tar.gz'
    if (record['source_revision'] != pin['source_revision']
            or record['files'].get(wheel_name) != pin['wheel_sha256']
            or record['files'].get(archive_name) != pin['acquisition_bundle_sha256']):
        raise ValueError('Cannot verify acquisition bootstrap: the SDK release record differs from the runtime pin.')
    entries = inventory(record)
    if args.archive is None:
        verify_snapshot(SNAPSHOT, entries)
        return
    archive_bytes = args.archive.read_bytes()
    if args.archive.name != archive_name or hashlib.sha256(archive_bytes).hexdigest() != pin['acquisition_bundle_sha256']:
        raise ValueError('Cannot refresh acquisition bootstrap: the archive does not match the pinned SDK release.')
    sources = {}
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode='r:gz') as archive:
        for member in archive:
            if (not member.isfile() or member.name not in entries or member.name in sources
                    or stat.S_IMODE(member.mode) != entries[member.name]['mode']):
                raise ValueError('Cannot refresh acquisition bootstrap: the archive differs from the release inventory.')
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError('Cannot refresh acquisition bootstrap: an archive member cannot be read.')
            sources[member.name] = stream.read()
            verify_bytes(member.name, sources[member.name], entries[member.name])
    if set(sources) != set(entries):
        raise ValueError('Cannot refresh acquisition bootstrap: the archive is missing release files.')
    if SNAPSHOT.parent.is_symlink():
        raise ValueError('Cannot refresh acquisition bootstrap: its parent directory is a symlink.')
    if SNAPSHOT.exists() or SNAPSHOT.is_symlink():
        extra = snapshot_files(SNAPSHOT) - set(entries)
        generated = {
            str(PurePosixPath(name).parent / '__pycache__' /
                (PurePosixPath(name).stem + '.' + sys.implementation.cache_tag + '.pyc'))
            for name in entries if name.endswith('.py')
        }
        if extra - generated:
            raise ValueError('Cannot refresh acquisition bootstrap: its directory contains files outside the new release.')
        for name in extra:
            cache = SNAPSHOT / name
            cache.unlink()
            if not any(cache.parent.iterdir()):
                cache.parent.rmdir()
    SNAPSHOT.mkdir(parents=True, exist_ok=True)
    published = False
    try:
        for name, data in sources.items():
            path = SNAPSHOT / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.acquisition-refresh-', dir=path.parent) as temporary:
                staged = Path(temporary) / path.name
                staged.write_bytes(data)
                staged.chmod(entries[name]['mode'])
                os.replace(staged, path)
                published = True
    except OSError as error:
        if published:
            detail = os.strerror(error.errno) if error.errno else 'local I/O failed'
            raise ValueError(f'Cannot refresh acquisition bootstrap: {detail}; the snapshot may be partially updated.') from error
        raise
    verify_snapshot(SNAPSHOT, entries)


if __name__ == '__main__':
    try:
        main()
    except json.JSONDecodeError:
        print('Cannot prepare acquisition bootstrap: the release pin or record is not valid JSON.', file=sys.stderr)
        raise SystemExit(2) from None
    except KeyError:
        print('Cannot prepare acquisition bootstrap: a required release pin or inventory field is missing.', file=sys.stderr)
        raise SystemExit(2) from None
    except TypeError:
        print('Cannot prepare acquisition bootstrap: a release pin or inventory field has the wrong type.', file=sys.stderr)
        raise SystemExit(2) from None
    except (tarfile.TarError, EOFError):
        print('Cannot refresh acquisition bootstrap: the pinned archive is not a readable gzip archive.', file=sys.stderr)
        raise SystemExit(2) from None
    except OSError as error:
        detail = os.strerror(error.errno) if error.errno else 'local I/O failed'
        print(f'Cannot prepare acquisition bootstrap: {detail}.', file=sys.stderr)
        raise SystemExit(2) from None
    except ValueError as error:
        print(error, file=sys.stderr)
        raise SystemExit(2) from None
