"""Check target lock selection and shared wheelhouse handoff."""

from hashlib import sha256
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import json
import runpy
import shutil
import subprocess
import sys
import tempfile
import tarfile
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
import zipfile


class WheelDownloadTests(unittest.TestCase):
    def test_native_backend_install_failure_is_not_a_missing_pool(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        check = helper['offline_native']
        namespace = check.__globals__
        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict(namespace, {'create_environment': lambda destination: destination / 'bin/python'}), \
                patch.object(namespace['subprocess'], 'run', side_effect=[
                    subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 1),
                ]):
            self.assertEqual(check(Path(temporary), 0), 2)

    def test_conflicting_compatible_wheel_is_preserved_unless_valid_alternative_exists(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool, inputs = root / 'pool', root / 'inputs'
            pool.mkdir()
            inputs.mkdir()
            shutil.copy('/reviewed-root/scripts/stage-wheels.py', inputs / 'stage-wheels.py')
            lock = inputs / 'requirements.lock'
            lock.write_text('example==1.0 \\\n    --hash=sha256:' + sha256(b'valid').hexdigest() + '\n')
            bad = pool / 'example-1.0-py3-none-any.whl'
            bad.write_bytes(b'conflict')
            check = helper['refuse_conflicting_wheels']
            with patch.dict(check.__globals__, {'POOL': pool}):
                with self.assertRaisesRegex(SystemExit, 'preserved'):
                    check(inputs, [(lock, set())])
                self.assertEqual(bad.read_bytes(), b'conflict')
                alternative = pool / 'example-1.0-py2.py3-none-any.whl'
                alternative.write_bytes(b'valid')
                check(inputs, [(lock, set())])
                alternative.unlink()
                check(inputs, [(lock, {'example'})])
                bad.unlink()
                local_version = pool / 'example-1.0+local-py3-none-any.whl'
                local_version.write_bytes(b'valid')
                self.assertFalse(check(inputs, [(lock, set())]))
                lock.write_text('example==not_a_version \\\n    --hash=sha256:' + sha256(b'valid').hexdigest() + '\n')
                with self.assertRaises(ValueError):
                    check(inputs, [(lock, set())])

    def test_native_warm_pool_uses_real_offline_pip_and_requires_source(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pool, inputs = root / 'pool', root / 'inputs'
            pool.mkdir()
            inputs.mkdir()
            shutil.copy('/reviewed-root/scripts/stage-wheels.py', inputs / 'stage-wheels.py')

            def wheel(name, version, module=None):
                path = pool / f'{name}-{version}-py3-none-any.whl'
                with zipfile.ZipFile(path, 'w') as archive:
                    info = f'{name}-{version}.dist-info'
                    archive.writestr(f'{info}/METADATA', f'Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n')
                    archive.writestr(f'{info}/WHEEL', 'Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
                    archive.writestr(f'{info}/RECORD', '')
                    if module is not None:
                        archive.writestr(f'{name}.py', module)
                return path

            backend = wheel('fixture_backend', '1.0', '''
from pathlib import Path
def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    directory = Path(metadata_directory) / "antlr4_python3_runtime-4.9.3.dist-info"
    directory.mkdir()
    (directory / "METADATA").write_text("Metadata-Version: 2.1\\nName: antlr4-python3-runtime\\nVersion: 4.9.3\\n")
    (directory / "WHEEL").write_text("Wheel-Version: 1.0\\nGenerator: fixture\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n")
    return directory.name
''')
            sdk = wheel('provider_core', '0.5.4')
            source = pool / 'antlr4-python3-runtime-4.9.3.tar.gz'
            data = b'[build-system]\nrequires=["fixture-backend==1.0"]\nbuild-backend="fixture_backend"\n'
            with tarfile.open(source, 'w:gz') as archive:
                info = tarfile.TarInfo('antlr4-python3-runtime-4.9.3/pyproject.toml')
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))

            def lock(name, version, artifact, destination):
                digest = sha256(artifact.read_bytes()).hexdigest()
                (inputs / destination).parent.mkdir(parents=True, exist_ok=True)
                (inputs / destination).write_text(f'{name}=={version} \\\n    --hash=sha256:{digest}\n')

            lock('fixture-backend', '1.0', backend, 'build-requirements.lock')
            lock('antlr4-python3-runtime', '4.9.3', source, 'requirements.lock')
            lock('provider-core', '0.5.4', sdk, 'dependencies/provider-core-native.lock')
            before = {path.name: (path.stat().st_ino, sha256(path.read_bytes()).hexdigest()) for path in pool.iterdir()}
            directory = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with patch.dict(helper['offline_native'].__globals__, {'POOL': pool}):
                    self.assertEqual(helper['offline_native'](inputs, directory), 0)
            finally:
                os.close(directory)
            self.assertEqual(before, {path.name: (path.stat().st_ino, sha256(path.read_bytes()).hexdigest()) for path in pool.iterdir()})
            runner_report = runpy.run_path('/reviewed-root/scripts/runner-wheel-report.py')['report']
            original_path = Path
            output = io.StringIO()
            with patch.dict(runner_report.__globals__, {'Path': lambda value: pool if value == '/pool' else inputs if value == '/input' else original_path(value)}), redirect_stdout(output):
                runner_report()
            reports = json.loads(output.getvalue())
            self.assertEqual(set(reports), {'build', 'science', 'sdk'})
            for name in reports:
                self.assertEqual(len(reports[name]['install']), 1)
            self.assertTrue(reports['science']['install'][0]['download_info']['url'].endswith('antlr4-python3-runtime-4.9.3.tar.gz'))
            def expected_offline_rejection(label, accepted_diagnostics):
                """A negative pip run is evidence only if it fails for the expected reason.

                Capture the child's actual stdout/stderr rather than allowing
                intentional pip errors to look like unhandled test failures.
                """
                failures = []
                def observed_run(command, **kwargs):
                    result = subprocess.run(command, capture_output=True, **kwargs)
                    if result.returncode:
                        failures.append((result.returncode,
                                         (result.stdout + result.stderr).decode('utf-8', errors='replace')))
                    return result

                descriptor = os.open(pool, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with patch.dict(helper['offline_native'].__globals__, {
                        'POOL': pool, 'subprocess': SimpleNamespace(
                            run=observed_run,
                            CalledProcessError=subprocess.CalledProcessError,
                        ),
                    }):
                        status = helper['offline_native'](inputs, descriptor)
                finally:
                    os.close(descriptor)
                self.assertEqual(len(failures), 1,
                    f"{label}: expected exactly one failing pip command; failures={failures!r}")
                code, diagnostic = failures[0]
                self.assertEqual(status, code, f"{label}: offline-native status disagrees with pip")
                self.assertNotEqual(code, 0)
                self.assertTrue(any(token in diagnostic for token in accepted_diagnostics),
                    f"{label}: pip failed for an unexpected reason:\n{diagnostic}")
                print(f"EXPECTED REJECTION [offline pip / {label}]: "
                      f"verified diagnostic, exit {code}", flush=True)

            issued_source = source.read_bytes()
            source.write_bytes(issued_source + b'corrupt')
            conflicting = source.read_bytes()
            with patch.dict(helper['verify_cached_antlr'].__globals__, {'POOL': pool}):
                with self.assertRaisesRegex(SystemExit, 'does not match'):
                    helper['verify_cached_antlr'](inputs)
            self.assertEqual(source.read_bytes(), conflicting)
            expected_offline_rejection(
                'tampered ANTLR source archive',
                ('THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE',),
            )
            self.assertEqual(source.read_bytes(), conflicting)
            source.write_bytes(issued_source)
            alternative = wheel('antlr4_python3_runtime', '4.9.3')
            (inputs / 'requirements.lock').write_text(
                'antlr4-python3-runtime==4.9.3 \\\n'
                f'    --hash=sha256:{sha256(source.read_bytes()).hexdigest()} \\\n'
                f'    --hash=sha256:{sha256(alternative.read_bytes()).hexdigest()}\n'
            )
            source.unlink()
            expected_offline_rejection(
                'source-only requirement with only a wheel available',
                ('No matching distribution found', 'Could not find a version that satisfies'),
            )
            self.assertTrue(alternative.is_file())

    def test_declared_torch_sources_match_each_target_lock(self):
        root = Path('/reviewed-root')
        sources = json.loads((root / 'containers/runner-lock/torch-sources.json').read_text())
        requirements = runpy.run_path(str(root / 'scripts/stage-wheels.py'))['requirements']
        locks = sorted((root / 'models').glob('*/runner/targets/*/requirements.lock'))
        self.assertTrue(locks)
        versions = set()
        for lock in locks:
            pins = requirements(lock.read_bytes())
            torch = [(version, hashes) for (name, version), hashes in pins.items() if name == 'torch']
            self.assertEqual(len(torch), 1, str(lock))
            version, hashes = torch[0]
            versions.add(version)
            parsed = urlsplit(sources[version])
            self.assertEqual(parsed.scheme, 'https')
            self.assertIn(parse_qs(parsed.fragment)['sha256'][0], hashes, str(lock))
        self.assertEqual(set(sources), versions)

    def test_shared_acquisition_reuses_the_source_lock(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        calls = []
        with tempfile.TemporaryDirectory() as temporary:
            lock = Path(temporary) / 'requirements.lock'
            lock.write_text('locked input')
            tool = Path(temporary) / 'wheelhouse-tool.pyz'
            def run(command, **options):
                calls.append(command)
                return subprocess.CompletedProcess(command, 0)
            with patch.object(helper['shared_acquire'].__globals__['subprocess'], 'run', side_effect=run):
                helper['shared_acquire'](tool, lock, 'https://pypi.org/simple', 'https://example.invalid/core.whl#sha256=' + 'a' * 64,
                                         required_sources=('antlr4-python3-runtime',))
        self.assertEqual(calls[0][1:4], ['-I', '-B', '-S'])
        self.assertEqual(calls[0][5], 'locate')
        self.assertIn('--source', calls[0])
        self.assertEqual(calls[0][calls[0].index('--require-source') + 1], 'antlr4-python3-runtime')
        self.assertEqual(calls[0][calls[0].index('--pool') + 1], '/pool')
        self.assertEqual(calls[1][1:4], ['-I', '-B', '-S'])
        self.assertEqual(calls[1][5], 'acquire')
        self.assertEqual(calls[1][calls[1].index('--source-lock') + 1], str(lock))
        self.assertEqual(calls[1][calls[1].index('--pool') + 1], '/pool')
        self.assertEqual(calls[1][calls[1].index('--require-sdist') + 1], 'antlr4-python3-runtime')

    def test_acquisition_selects_and_verifies_the_lock_for_its_mode(self):
        helper = runpy.run_path('/reviewed-root/scripts/download-wheels.py')
        main = helper['main']
        original_path = Path
        for mode in ('common', 'native'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                inputs, pool = (root / name for name in ('input', 'pool'))
                for directory in (inputs, pool):
                    directory.mkdir()
                lock_name = 'dependencies/provider-core-api.lock' if mode == 'common' else 'dependencies/provider-core-native.lock'
                hash_name = 'provider_core-0.5.0-install.lock' if mode == 'common' else 'provider_core-0.5.0-native-install.lock'
                lock = inputs / lock_name
                lock.parent.mkdir()
                lock.write_bytes(b'provider-core==0.5.0 \\\n    --hash=sha256:' + b'1' * 64 + b'\n')
                shutil.copy('/reviewed-root/scripts/stage-wheels.py', inputs / 'stage-wheels.py')
                (inputs / 'dependencies/provider-core-release.json').write_text(json.dumps({
                    'files': {
                        'provider_core-0.5.0-py3-none-any.whl': '1' * 64,
                        'provider_core-0.5.0-install.lock': sha256(lock.read_bytes()).hexdigest(),
                        'provider_core-0.5.0-native-install.lock': sha256(lock.read_bytes()).hexdigest(),
                        'acquisition-owner-0.5.0.tar.gz': 'c' * 64,
                    },
                }))
                if mode == 'common':
                    (inputs / 'pyproject.toml').write_text('[project]\ndependencies=["provider-core[api]==0.5.0"]\n')
                (inputs / 'Dockerfile.lock').write_text(
                    'ENTRYPOINT ["pip", "--find-links", "https://example.invalid/wheels", '
                    '"--index-url", "https://example.invalid/simple"]\n'
                )
                (inputs / 'build-requirements.lock').write_bytes(
                    b'setuptools==78.1.0 \\\n    --hash=sha256:' + b'c' * 64 + b'\n'
                )
                (inputs / 'requirements.lock').write_bytes(
                    b'torch==2.12.0+cpu \\\n    --hash=sha256:' + b'a' * 64 + b'\n'
                    b'antlr4-python3-runtime==4.9.3 \\\n    --hash=sha256:' + b'b' * 64 + b'\n'
                )
                (inputs / 'torch-sources.json').write_text(json.dumps({'2.12.0+cpu': 'https://example.invalid/torch.whl#sha256=' + 'a' * 64}))
                tool_bytes = b'cached tool'
                (inputs / 'wheelhouse-tool-release.json').write_text(json.dumps({
                    'version': '0.5.11', 'sha256': sha256(tool_bytes).hexdigest(),
                }))
                shutil.copy('/reviewed-root/scripts/acquire-wheelhouse-tool.py', inputs / 'acquire-wheelhouse-tool.py')
                (pool / 'wheelhouse-tool-0.5.11.pyz').write_bytes(tool_bytes)
                shared = []
                namespace = main.__globals__
                with patch.dict(namespace, {
                    'Path': lambda value: inputs if value == '/input' else original_path(value),
                    'POOL': pool,
                    'shared_acquire': lambda tool, selected, index, *sources, **settings: shared.append((selected, index, sources, settings)),
                }), patch.object(sys, 'argv', ['download-wheels.py', 'system', mode]), \
                        patch.dict(namespace, {'offline_native': lambda *args: 1}), \
                        patch.object(namespace['subprocess'], 'run', return_value=subprocess.CompletedProcess([], 1)) as worker:
                    if mode == 'common':
                        cached_tool = pool / 'wheelhouse-tool-0.5.11.pyz'
                        worker.return_value = subprocess.CompletedProcess([], 0)
                        main(check_only=True)
                        self.assertEqual(worker.call_count, 1)
                        worker.reset_mock()
                        cached_tool.unlink()
                        with self.assertRaises(SystemExit) as missing:
                            main(check_only=True)
                        self.assertEqual(missing.exception.code, 3)
                        worker.return_value = subprocess.CompletedProcess([], 1)
                        with patch.dict(namespace, {'refuse_conflicting_wheels': lambda *_args: False}):
                            with self.assertRaisesRegex(SystemExit, 'offline pip failed'):
                                main(check_only=True)
                        cached_tool.write_bytes(b'conflicting tool')
                        with self.assertRaisesRegex(SystemExit, 'does not match'):
                            main(check_only=True)
                        self.assertEqual(cached_tool.read_bytes(), b'conflicting tool')
                        cached_tool.write_bytes(tool_bytes)
                        worker.reset_mock()
                    if mode == 'native':
                        source = pool / 'antlr4-python3-runtime-4.9.3.tar.gz'
                        source.write_bytes(b'conflicting source')
                        with self.assertRaisesRegex(SystemExit, 'does not match'):
                            main()
                        worker.assert_not_called()
                        self.assertEqual(source.read_bytes(), b'conflicting source')
                        source.unlink()
                        wheel = pool / 'torch-2.12.0+cpu-py3-none-any.whl'
                        wheel.write_bytes(b'conflicting wheel')
                        with self.assertRaisesRegex(SystemExit, 'preserved'):
                            main()
                        worker.assert_not_called()
                        self.assertEqual(wheel.read_bytes(), b'conflicting wheel')
                        wheel.unlink()
                        with patch.dict(namespace, {'verify_cached_antlr': lambda _inputs: True,
                                                    'refuse_conflicting_wheels': lambda *_args: False}):
                            with self.assertRaisesRegex(SystemExit, 'offline pip failed'):
                                main(check_only=True)
                        worker.assert_not_called()
                    main()
                    self.assertEqual(shared[-1][0], lock)
                    self.assertIn('https://github.com/', shared[-1][2][0])
                    if mode == 'native':
                        self.assertEqual(shared[1][0], inputs / 'requirements.lock')
                        self.assertEqual(shared[1][3]['required_sources'], ('antlr4-python3-runtime',))
                    shared.clear()
                    if mode == 'native':
                        source_path = inputs / 'torch-sources.json'
                        declared_sources = source_path.read_text()
                        source_path.write_text('{}')
                        with self.assertRaises(SystemExit):
                            main()
                        self.assertEqual(shared, [])
                        source_path.write_text(declared_sources)
                    release_path = inputs / 'dependencies/provider-core-release.json'
                    release = json.loads(release_path.read_text())
                    release['files']['provider_core-0.4.0-py3-none-any.whl'] = '4' * 64
                    release_path.write_text(json.dumps(release))
                    worker.reset_mock()
                    with self.assertRaises(SystemExit):
                        main()
                    worker.assert_not_called()
                    self.assertEqual(shared, [])
                    del release['files']['provider_core-0.4.0-py3-none-any.whl']
                    release_path.write_text(json.dumps(release))
                    if mode == 'common':
                        worker.reset_mock()
                        worker.side_effect = [subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], 0)]
                        main()
                        self.assertEqual(worker.call_count, 2)
                        self.assertEqual(shared, [])
                        worker.side_effect = [subprocess.CompletedProcess([], 0), subprocess.CompletedProcess([], -2)]
                        with self.assertRaises(SystemExit) as stopped:
                            main()
                        self.assertEqual(stopped.exception.code, 130)
                        self.assertEqual(shared, [])
                        worker.side_effect = None
                    else:
                        worker.reset_mock()
                        with patch.dict(namespace, {'offline_native': lambda *args: 0}):
                            main()
                        worker.assert_not_called()
                        with patch.dict(namespace, {'offline_native': lambda *args: -2}):
                            with self.assertRaises(SystemExit) as stopped:
                                main()
                        self.assertEqual(stopped.exception.code, 130)
                        self.assertEqual(shared, [])
                        with patch.dict(namespace, {'offline_native': lambda *args: 137}):
                            with self.assertRaises(SystemExit) as stopped:
                                main()
                        self.assertEqual(stopped.exception.code, 137)
                        self.assertEqual(shared, [])
                        with patch.dict(namespace, {'offline_native': lambda *args: 2}):
                            with self.assertRaises(SystemExit) as stopped:
                                main()
                        self.assertEqual(stopped.exception.code, 2)
                        self.assertEqual(shared, [])
                    original_lock = lock.read_bytes()
                    lock.write_bytes(original_lock + b'provider-core==0.4.0 \\\n    --hash=sha256:' + b'3' * 64 + b'\n')
                    release['files'][hash_name] = sha256(lock.read_bytes()).hexdigest()
                    release_path.write_text(json.dumps(release))
                    worker.reset_mock()
                    with self.assertRaises(SystemExit):
                        main()
                    worker.assert_not_called()
                    self.assertEqual(shared, [])
                    lock.write_bytes(original_lock)
                    release['files'][hash_name] = sha256(original_lock).hexdigest()
                    release['files']['provider_core-0.5.0-py3-none-any.whl'] = '2' * 64
                    release_path.write_text(json.dumps(release))
                    with self.assertRaises(SystemExit):
                        main()
                    self.assertEqual(shared, [])
                    release['files']['provider_core-0.5.0-py3-none-any.whl'] = '1' * 64
                    release_path.write_text(json.dumps(release))
                    lock.write_bytes(b'tampered')
                    with self.assertRaises(SystemExit):
                        main()
                    self.assertEqual(shared, [])
                    lock.write_bytes(original_lock)
                    worker.return_value = subprocess.CompletedProcess([], 0)
                    with patch.dict(namespace, {'offline_native': lambda *args: 0,
                                                'verify_cached_antlr': lambda _inputs: True}):
                        main(check_only=True)
                    self.assertEqual(shared, [])
