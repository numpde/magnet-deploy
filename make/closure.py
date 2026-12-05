"""Admit and publish the reviewed Magnet scientific source closure."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from make.bootstrap.acquisition.acquisition_tool.context import materialize_git, read_regular_file, source_git


def scientific_settings() -> dict[str, str]:
    """Read the model wrapper's reviewed source revision and identities."""

    return {
        setting_name: os.environ['MAGNET_CLOSURE_' + setting_name]
        for setting_name in (
            'MODEL_ROOT',
            'REVISION',
            'FETCH_REF',
            'EXPECTED_SHA256',
            'EXPECTED_MANIFEST_SHA256',
            'SOURCE_MANIFEST_PATH',
        )
    }


def admit_installed(model_root: Path, source_manifest: bytes) -> None:
    """Require the exact scientific leaf set, bytes and executable intent."""
    expected_leaves = {}

    for manifest_line in source_manifest.decode('ascii').splitlines():
        (expected_digest, relative_source) = manifest_line.split('  ', 1)
        (source_bytes, _) = read_regular_file(model_root / relative_source)

        if not (hashlib.sha256(source_bytes).hexdigest() == expected_digest):
            raise ValueError(f'Cannot admit Magnet scientific source: {relative_source=} differs from its reviewed identity')

        expected_leaves[relative_source] = expected_digest

    actual_leaves = set()
    expected_directories = {Path('magnet')}

    for relative_source in expected_leaves:
        expected_directories.update(Path(relative_source).parents)

    expected_directories.discard(Path())
    actual_directories = set()

    for installed_source in (model_root / 'magnet').rglob('*'):
        if installed_source.is_symlink():
            raise ValueError('Cannot admit Magnet scientific source: its installed closure contains a symlink')

        if installed_source.is_file():
            actual_leaves.add(str(installed_source.relative_to(model_root)))
        elif installed_source.is_dir():
            actual_directories.add(installed_source.relative_to(model_root))
        else:
            raise ValueError('Cannot admit Magnet scientific source: its installed closure contains a non-regular entry')

    actual_directories.add(Path('magnet'))

    if not ((actual_leaves == expected_leaves.keys()) and (actual_directories == expected_directories)):
        raise ValueError('Cannot admit Magnet scientific source: installed leaf inventory differs from the reviewed manifest')


def prepare_closure(operation_run: Path, closure_action: str, closure_selection: dict[str, str]) -> None:
    """Delegate committed-file materialization and admit the scientific digest."""
    model_root = Path(closure_selection['MODEL_ROOT'])

    if closure_action == '--check-installed':
        (source_manifest, _) = read_regular_file(Path(closure_selection['SOURCE_MANIFEST_PATH']))

        if not (hashlib.sha256(source_manifest).hexdigest() == closure_selection['EXPECTED_MANIFEST_SHA256']):
            raise ValueError('Cannot admit Magnet closure: source manifest differs from its reviewed identity')

        admit_installed(model_root, source_manifest)

        return

    upstream_directory = Path(os.environ['MAGNET_DIR'])

    # The immutable commit is the admitted scientific source. The branch is a
    # recovery hint, not a second mutable selection authority.
    try:
        source_git(upstream_directory, 'cat-file', '-e', closure_selection['REVISION'] + '^{commit}')
    except subprocess.CalledProcessError as revision_failure:
        raise ValueError(
            f'Cannot prepare Magnet closure: selected revision is unavailable; acquire {closure_selection["FETCH_REF"]!r} from the declared upstream before retrying'
        ) from revision_failure

    selected_leaves = (model_root / 'magnet_closure.paths').read_text().splitlines()

    source_inventory = materialize_git(
        repository_root=upstream_directory,
        source_revision=closure_selection['REVISION'],
        capture_directory=operation_run / 'inputs/upstream',
        source_selectors=[
            ('src/magnet/' + relative_source)
            for relative_source in selected_leaves
        ],
    )

    inventory_by_path = {
        source_entry['path'].removeprefix('src/magnet/'): source_entry
        for source_entry in source_inventory
    }

    closure_bytes = (
        ''
        .join(
            f'{inventory_by_path[relative_source]["mode"]} {inventory_by_path[relative_source]["sha256"]} {relative_source}\n'
            for relative_source in selected_leaves
        )
        .encode()
    )

    if not (hashlib.sha256(closure_bytes).hexdigest() == closure_selection['EXPECTED_SHA256']):
        raise ValueError('Cannot prepare Magnet closure: selected source bytes or modes differ from the reviewed scientific closure')

    source_manifest = (
        ''
        .join(
            f'{inventory_by_path[relative_source]["sha256"]}  magnet/{relative_source}\n'
            for relative_source in selected_leaves
        )
        .encode()
    )

    if not (hashlib.sha256(source_manifest).hexdigest() == closure_selection['EXPECTED_MANIFEST_SHA256']):
        raise ValueError('Cannot prepare Magnet closure: projected source manifest differs from its reviewed identity')

    candidate_root = operation_run / 'inputs/upstream/src'

    admit_installed(candidate_root, source_manifest)

    if closure_action == '--check':
        (published_manifest, _) = read_regular_file(Path(closure_selection['SOURCE_MANIFEST_PATH']))

        if not (published_manifest == source_manifest):
            raise ValueError('Cannot admit Magnet closure: published manifest differs from the selected scientific source')

        admit_installed(model_root, source_manifest)

        for relative_source in selected_leaves:
            (_, installed_mode) = read_regular_file(model_root / 'magnet' / relative_source)
            (_, candidate_mode) = read_regular_file(candidate_root / 'magnet' / relative_source)

            if not (bool(installed_mode & 0o100) == bool(candidate_mode & 0o100)):
                raise ValueError(f'Cannot admit Magnet scientific source: {relative_source=} has changed executable intent')

    (operation_run / 'inputs/magnet-closure.sha256').write_bytes(source_manifest)


def publish_closure(operation_run: Path, closure_selection: dict[str, str]) -> None:
    """Retain predecessor recovery until the new scientific closure is verified."""
    model_root = Path(closure_selection['MODEL_ROOT'])
    installed_closure = model_root / 'magnet'
    previous_closure = model_root / 'magnet.old'
    prepared_closure = operation_run / 'inputs/upstream/src/magnet'
    selected_manifest = operation_run / 'inputs/magnet-closure.sha256'

    if previous_closure.exists():
        if installed_closure.exists():
            admit_installed(model_root, selected_manifest.read_bytes())
            shutil.rmtree(previous_closure)
        else:
            previous_closure.rename(installed_closure)

    if installed_closure.exists():
        installed_closure.rename(previous_closure)

    try:
        prepared_closure.rename(installed_closure)
    except OSError:
        if previous_closure.exists() and not installed_closure.exists():
            previous_closure.rename(installed_closure)

        raise

    selected_manifest.replace(Path(closure_selection['SOURCE_MANIFEST_PATH']))
    admit_installed(model_root, Path(closure_selection['SOURCE_MANIFEST_PATH']).read_bytes())

    if previous_closure.exists():
        shutil.rmtree(previous_closure)


def main() -> None:
    """Run one scientific phase beneath the shared host operation."""
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument('phase', choices=('prepare', 'publish'))
    argument_parser.add_argument('run', type=Path)
    argument_parser.add_argument('closure_action', choices=('--check', '--write', '--check-installed'))
    command_options = argument_parser.parse_args()
    closure_selection = scientific_settings()

    if command_options.phase == 'prepare':
        prepare_closure(command_options.run, command_options.closure_action, closure_selection)
    else:
        publish_closure(command_options.run, closure_selection)

    (command_options.run / 'closure.json').write_text(
        json.dumps(
            {
                'source_revision': closure_selection['REVISION'],
                'manifest_sha256': closure_selection['EXPECTED_MANIFEST_SHA256'],
            }
        )
    )


if __name__ == '__main__':
    main()
