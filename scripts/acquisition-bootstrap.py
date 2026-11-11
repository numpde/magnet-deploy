#!/usr/bin/env python3
"""Check or refresh the released owner during quiescent source maintenance."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import shutil
import stat
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[1]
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


def verify_snapshot(snapshot, entries, *, allow_generated_bytecode=False):
    allowed_files = set(entries)
    if allow_generated_bytecode:
        allowed_files.update(
            str(PurePosixPath(name).parent / '__pycache__' /
                (PurePosixPath(name).stem + '.' + sys.implementation.cache_tag + '.pyc'))
            for name in entries if name.endswith('.py')
        )
    actual = snapshot_files(snapshot)
    if not set(entries) <= actual or actual - allowed_files:
        raise ValueError('Cannot verify acquisition bootstrap: the snapshot files differ from the release inventory.')
    allowed_directories = {parent.as_posix() for name in allowed_files
                           for parent in PurePosixPath(name).parents if parent != PurePosixPath('.')}
    for current, directories, _files in os.walk(snapshot, followlinks=False, onerror=raise_walk_error):
        for name in directories:
            if (Path(current) / name).relative_to(snapshot).as_posix() not in allowed_directories:
                raise ValueError('Cannot verify acquisition bootstrap: its directories differ from the release inventory.')
    for name, entry in entries.items():
        path = snapshot / name
        verify_bytes(name, path.read_bytes(), entry)
        if path.stat().st_mode & 0o111 != entry['mode'] & 0o111:
            raise ValueError(f'Cannot verify acquisition bootstrap: {name} has the wrong executable bits.')


def read_release_record(path):
    reader = runpy.run_path(str(ROOT / 'scripts/stage-wheels.py'))
    try:
        return reader['read_release'](path)
    except reader['WheelStagingRefused'] as error:
        raise ValueError(f'Cannot prepare acquisition bootstrap: {error}.') from error


def refresh(archive_path, snapshot, record_output, record_bytes):
    if snapshot.parent.is_symlink():
        raise ValueError('Cannot refresh acquisition bootstrap: its parent directory is a symlink.')
    if snapshot.exists() or snapshot.is_symlink():
        previous = read_release_record(record_output)
        verify_snapshot(snapshot, inventory(previous), allow_generated_bytecode=True)
    staged_record = None
    try:
        with tempfile.NamedTemporaryFile(dir=record_output.parent, prefix='.acquisition-record-', delete=False) as output:
            staged_record = Path(output.name)
            output.write(record_bytes)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
            os.fsync(output.fileno())
        record = read_release_record(staged_record)
        _stage_and_publish(archive_path, snapshot, record_output, staged_record, record)
    finally:
        if staged_record is not None:
            staged_record.unlink(missing_ok=True)


def _stage_and_publish(archive_path, snapshot, record_output, staged_record, record):
    version = record['version']
    archive_name = f'acquisition-owner-{version}.tar.gz'
    entries = inventory(record)
    archive_bytes = archive_path.read_bytes()
    if archive_path.name != archive_name or hashlib.sha256(archive_bytes).hexdigest() != record['acquisition_bundle_sha256']:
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
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.acquisition-', dir=snapshot.parent))
    backup = None
    try:
        for name, data in sources.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(entries[name]['mode'])
        for directory, _children, _files in os.walk(stage):
            Path(directory).chmod(0o755)
        verify_snapshot(stage, entries)
        if snapshot.exists():
            backup = Path(tempfile.mkdtemp(prefix='.acquisition-previous-', dir=snapshot.parent))
            backup.rmdir()
            snapshot.rename(backup)
        try:
            stage.rename(snapshot)
            os.replace(staged_record, record_output)
        except BaseException:
            if not stage.exists() and snapshot.exists():
                snapshot.rename(stage)
            if backup is not None:
                backup.rename(snapshot)
                backup = None
            raise
        if backup is not None:
            try:
                shutil.rmtree(backup)
            except OSError as error:
                raise ValueError(f'Acquisition bootstrap replacement published; cannot remove previous snapshot at {backup}.') from error
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, help='refresh from the pinned acquisition source archive')
    parser.add_argument('--issuer', type=Path, help='incoming release record for an explicit refresh')
    args = parser.parse_args()
    if args.archive is None:
        if args.issuer is not None:
            raise ValueError('Cannot refresh acquisition bootstrap: an incoming issuer requires an archive.')
        verify_snapshot(SNAPSHOT, inventory(read_release_record(RECORD)))
        return
    if args.issuer is None:
        raise ValueError('Cannot refresh acquisition bootstrap: supply the incoming release record.')
    refresh(args.archive, SNAPSHOT, RECORD, args.issuer.read_bytes())


if __name__ == '__main__':
    try:
        main()
    except json.JSONDecodeError:
        print('Cannot prepare acquisition bootstrap: the release record is not valid JSON.', file=sys.stderr)
        raise SystemExit(2) from None
    except KeyError:
        print('Cannot prepare acquisition bootstrap: a required release record or inventory field is missing.', file=sys.stderr)
        raise SystemExit(2) from None
    except TypeError:
        print('Cannot prepare acquisition bootstrap: a release record or inventory field has the wrong type.', file=sys.stderr)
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
