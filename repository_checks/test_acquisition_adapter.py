"""Exercise wheelhouse selection through the shared-owner contract."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path('/reviewed-root')

OWNER = r'''#!/usr/bin/env bash
acquisition_scope() (
    local receipt='' endpoint='' image='' status
    while [[ $# -gt 0 && $1 != -- ]]; do
        case "$1" in
            --endpoint) endpoint=$2 ;;
            --bootstrap-image) image=$2 ;;
            --retired-receipt) receipt=$2 ;;
            *) return 90 ;;
        esac
        shift 2
    done
    [[ "$endpoint" == unix:///fixture.sock && "$image" == docker.io/library/python:*@sha256:* && -n "$receipt" ]] || return 90
    shift
    if "$@"; then status=0; else status=$?; fi
    if [[ ${FAKE_UNCERTAIN:-0} != 1 ]]; then printf 'retired\n' > "$receipt"; fi
    return "$status"
)
acquisition_set_route() { printf 'route %s\n' "$1" >> "$FAKE_EVENTS"; }
acquisition_worker() {
    [[ "$1 $2" == '--timeout 21600' ]] || return 91
    local phase=$3 result_name=$4 image=$5 create_name=$6 app_name=$7
    local -n create_ref=$create_name app_ref=$app_name
    [[ "$image" == "$FAKE_DOCKER_IMAGE_ID" ]] || return 92
    printf '%s\n' "$image" >> "$FAKE_IMAGES"
    [[ " ${create_ref[*]} " != *' --network '* && " ${create_ref[*]} " != *' --user '* ]] || return 93
    [[ "${app_ref[2]}" == '-B' ]] || return 94
    printf '%s %s %s\n' "$phase" "${app_ref[5]}" "${app_ref[6]}" >> "$FAKE_EVENTS"
    if [[ ${FAKE_FAILURE:-0} == 1 ]]; then return 7; fi
    if [[ -n ${FAKE_WORKER_EXIT:-} ]]; then printf -v "$result_name" '%s' "$FAKE_WORKER_EXIT"; return 0; fi
    if [[ "$phase" == online ]]; then
        : > "$FAKE_ACQUIRED"
        printf -v "$result_name" '%s' 0
    elif [[ ${FAKE_MISSING:-0} == 1 && ! -e "$FAKE_ACQUIRED" ]]; then
        printf -v "$result_name" '%s' 3
    else
        printf -v "$result_name" '%s' 0
    fi
}
'''


class AcquisitionAdapterTests(unittest.TestCase):
    def fixture(self, root):
        for name in ('make', 'scripts', 'dependencies', 'containers/provider', 'containers/runner-lock',
                     'models/e_01_jvae_nmrexp/runner/targets/cpu-x86_64',
                     'make/bootstrap/acquisition/acquisition_tool', 'tmp', 'pool'):
            (root / name).mkdir(parents=True, exist_ok=True)
        for name in ('download-wheels.sh', 'download-wheels.py', 'operator-input.sh',
                     'list-runner-targets.sh', 'acquire-wheelhouse-tool.py',
                     'provider-wheel-report.py', 'stage-wheels.py', 'image-operation-lock.sh'):
            shutil.copyfile(ROOT / 'scripts' / name, root / 'scripts' / name)
        (root / 'make/bootstrap/acquisition/tools/work.py').parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / 'make/bootstrap/acquisition/tools/work.py', root / 'make/bootstrap/acquisition/tools/work.py')
        (root / 'scripts/list-runner-targets.sh').chmod(0o755)
        for name in ('pyproject.toml', 'requirements.lock', 'dependencies/provider-core-api.lock',
                     'dependencies/provider-core-native.lock', 'dependencies/provider-core-release.json',
                     'wheelhouse-tool-release.json', 'containers/provider/Dockerfile',
                     'containers/runner-lock/torch-sources.json'):
            shutil.copyfile(ROOT / name, root / name)
        runner = root / 'models/e_01_jvae_nmrexp/runner'
        (runner / 'pyproject.toml').write_text('[project]\nname = "fixture"\n')
        (runner / 'build-requirements.lock').write_text('# fixture\n')
        target = runner / 'targets/cpu-x86_64'
        (target / 'Dockerfile.lock').write_text('FROM docker.io/library/python:3.12-fixture@sha256:' + 'a' * 64 + '\n')
        (target / 'Dockerfile.lock.dockerignore').write_text('*\n')
        (target / 'requirements.lock').write_text('# fixture\n')
        shutil.copyfile(target / 'Dockerfile.lock', runner / 'Dockerfile.runner')
        shutil.copytree(ROOT / 'make/bootstrap/acquisition/acquisition_tool/installer',
                        root / 'make/bootstrap/acquisition/acquisition_tool/installer')
        shutil.copyfile(ROOT / 'make/bootstrap/acquisition/type_requirements.py',
                        root / 'make/bootstrap/acquisition/type_requirements.py')
        (root / 'make/bootstrap/acquisition/acquisition_tool/owner.sh').write_text(OWNER)
        (root / 'make/bootstrap/acquisition/acquisition_tool/source_update.py').write_text('# The verifier has independent tests.\n')

    def invoke(self, root, **additions):
        environment = os.environ | {
            'PATH': '/test-tools:' + os.environ['PATH'],
            'BASH_FUNC_git%%': '() { [[ "$1" == -C && "$3 $4" == "rev-parse HEAD" ]] || return 90; printf "%040d\\n" 1; }',
            'RUNNER_INPUT_ORIGIN': 'command line', 'RUNNER_INPUT': 'e_01_jvae_nmrexp',
            'TARGET_INPUT_ORIGIN': 'command line', 'TARGET_INPUT': 'cpu-x86_64',
            'WHEELHOUSE_INPUT_ORIGIN': 'command line', 'WHEELHOUSE_INPUT': str(root / 'pool'),
            'NETWORK_INTERFACE_INPUT_ORIGIN': 'command line', 'NETWORK_INTERFACE_INPUT': 'system',
            'DOCKER_HOST': 'unix:///fixture.sock', 'MAGNET_DOCKER_ENDPOINT': 'unix:///fixture.sock',
            'FAKE_DOCKER_IMAGE_ID': 'sha256:' + '1' * 64, 'TMPDIR': str(root / 'tmp'),
            'FAKE_EVENTS': str(root / 'events'), 'FAKE_ACQUIRED': str(root / 'acquired'),
            'FAKE_IMAGES': str(root / 'images'),
        } | additions
        return subprocess.run(['bash', 'scripts/download-wheels.sh'], cwd=root, env=environment,
                              capture_output=True, text=True, timeout=15, check=False)

    def test_warm_check_never_selects_route_and_cold_check_rechecks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            result = self.invoke(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'events').read_text().splitlines(),
                             ['offline common check', 'offline native check'])
            images = (root / 'images').read_text().splitlines()
            self.assertEqual(images, ['sha256:' + '1' * 64] * 2)
            (root / 'events').unlink()
            result = self.invoke(root, FAKE_MISSING='1')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / 'events').read_text().splitlines(),
                             ['offline common check', 'route system', 'online common acquire',
                              'offline common check', 'offline native check'])
            self.assertEqual(len(list((root / 'tmp').glob('*_acquire'))), 2)

    def test_owner_failure_does_not_become_a_miss_and_unknown_retirement_keeps_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            result = self.invoke(root, FAKE_FAILURE='1', FAKE_UNCERTAIN='1')
            self.assertEqual(result.returncode, 7, result.stderr)
            self.assertEqual((root / 'events').read_text().splitlines(), ['offline common check'])
            self.assertIn('Cannot confirm acquisition retirement', result.stderr)
            self.assertEqual(len(list((root / 'tmp').iterdir())), 1)

    def test_settled_worker_failure_preserves_status_without_starting_route(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            result = self.invoke(root, FAKE_WORKER_EXIT='2')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual((root / 'events').read_text().splitlines(), ['offline common check'])
            self.assertEqual(len(list((root / 'tmp').glob('*.failed'))), 1)

    def test_installer_failure_is_terminal_only_when_its_outcome_is_settled(self):
        for status in (7, 124):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                self.fixture(root)
                result = self.invoke(root, FAKE_INSTALLER_BUILD_STATUS=str(status))
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertFalse((root / 'events').exists())
                self.assertEqual(len(list((root / 'tmp').glob('*.in-progress'))), int(status == 124))
                self.assertEqual(len(list((root / 'tmp').glob('*.failed'))), int(status == 7))

    def test_success_without_retirement_receipt_does_not_claim_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            result = self.invoke(root, FAKE_UNCERTAIN='1')
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('did not provide its completed receipt', result.stderr)
            self.assertNotIn('Common dependencies and all selected', result.stdout)
            self.assertEqual(len(list((root / 'tmp').iterdir())), 1)

    def test_invalid_bootstrap_image_fails_before_allocating_scope_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            self.fixture(root)
            (root / 'containers/provider/Dockerfile').write_text('FROM unpinned\n')
            result = self.invoke(root)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn('provider Dockerfile', result.stderr)
            self.assertNotIn('retirement', result.stderr)
            self.assertEqual(list((root / 'tmp').iterdir()), [])
