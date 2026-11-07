"""Keep the shared cache outside the captured build except selected wheels."""

from hashlib import sha256
import json
from importlib import metadata
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


_HELPER = runpy.run_path("/reviewed-root/scripts/stage-wheels.py")
_INSTALLER = runpy.run_path("/reviewed-root/scripts/install-native-sdk.py")


class WheelStagingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.context = self.root / "context"
        self.cache = self.root / "cache"
        self.context.mkdir()
        (self.context / "dependencies").mkdir()
        self.cache.mkdir()
        self.core = self.cache / "provider_core-0.2.0-py3-none-any.whl"
        self.core.write_bytes(b"synthetic wheel bytes")
        native_lock = (
            "provider-core==0.2.0 \\\n    --hash=sha256:"
            + sha256(self.core.read_bytes()).hexdigest() + "\n"
        ).encode()
        lock = native_lock + (
            "api-dependency==3.0 \\\n    --hash=sha256:" + "d" * 64 + "\n"
        ).encode()
        (self.context / "dependencies/provider-core-api.lock").write_bytes(lock)
        (self.context / "dependencies/provider-core-native.lock").write_bytes(native_lock)
        (self.context / "requirements.lock").write_text(
            "selected-dependency==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n"
        )
        (self.context / "pyproject.toml").write_text(
            '[project]\ndependencies = ["provider-core[api]==0.2.0"]\n'
        )
        (self.context / "dependencies/provider-core-release.json").write_text(json.dumps({
            "files": {
                "provider_core-0.2.0-py3-none-any.whl": sha256(self.core.read_bytes()).hexdigest(),
                "provider_core-0.2.0-install.lock": sha256(lock).hexdigest(),
                "provider_core-0.2.0-native-install.lock": sha256(native_lock).hexdigest(),
                "acquisition-owner-0.2.0.tar.gz": "a" * 64,
            },
        }))

    def test_api_staging_requires_explicit_shared_api_profile(self):
        (self.context / "pyproject.toml").write_text(
            '[project]\ndependencies = ["provider-core==0.2.0"]\n'
        )
        with self.assertRaises(_HELPER["WheelStagingRefused"]):
            _HELPER["stage"](self.context, self.cache)
        self.assertFalse((self.context / ".wheelhouse").exists())

    def test_stages_selected_candidates_without_opening_unrelated_cache_entries(self):
        selected = self.cache / "selected_dependency-1.0-py3-none-any.whl"
        selected.write_bytes(b"pip admits dependency hashes during installation")
        api = self.cache / "api_dependency-3.0-py3-none-any.whl"
        api.write_bytes(b"API-only dependency")
        unrelated = self.cache / "unrelated_model-9.0-py3-none-any.whl"
        unrelated.symlink_to(self.root / "missing")
        _HELPER["stage"](self.context, self.cache)
        self.assertEqual(
            {path.name for path in (self.context / ".wheelhouse").iterdir()},
            {self.core.name, selected.name, api.name},
        )
        self.assertEqual((self.context / ".wheelhouse" / self.core.name).read_bytes(), self.core.read_bytes())

    def test_rejects_changed_core_bytes_before_build(self):
        self.core.write_bytes(b"different bytes")
        with self.assertRaisesRegex(_HELPER["WheelStagingRefused"], "staged core wheel"):
            _HELPER["stage"](self.context, self.cache)

    def test_stages_issued_core_separately_from_dependency_cache(self):
        artifacts = self.root / "issued"
        artifacts.mkdir()
        self.core.rename(artifacts / self.core.name)
        self.core.write_bytes(b"stale cache copy must not override issued artifact")
        dependency = self.cache / "selected_dependency-1.0-py3-none-any.whl"
        dependency.write_bytes(b"installer checks third-party hashes")
        _HELPER["stage"](
            self.context, self.cache, provider_core_artifacts=artifacts,
        )
        self.assertEqual(
            (self.context / ".wheelhouse" / self.core.name).read_bytes(),
            (artifacts / self.core.name).read_bytes(),
        )
        self.assertTrue((self.context / ".wheelhouse" / dependency.name).is_file())
        self.assertEqual(self.core.read_bytes(), b"stale cache copy must not override issued artifact")

    def test_missing_issued_core_does_not_fall_back_to_cache(self):
        artifacts = self.root / "issued"
        artifacts.mkdir()
        with self.assertRaisesRegex(_HELPER["WheelStagingRefused"], "pinned core wheel"):
            _HELPER["stage"](
                self.context, self.cache, provider_core_artifacts=artifacts,
            )

    def test_issued_core_must_match_captured_release_pin(self):
        artifacts = self.root / "issued"
        artifacts.mkdir()
        (artifacts / self.core.name).write_bytes(b"different issued bytes")
        with self.assertRaisesRegex(_HELPER["WheelStagingRefused"], "staged core wheel"):
            _HELPER["stage"](
                self.context, self.cache, provider_core_artifacts=artifacts,
            )

    def test_rejects_changed_shared_lock_before_constraint_resolution(self):
        lock = self.context / "dependencies/provider-core-api.lock"
        issued = lock.read_bytes()
        lock.write_bytes(b"changed")
        with self.assertRaisesRegex(_HELPER["WheelStagingRefused"], "install lock"):
            _HELPER["verify_release"](self.context)
        self.assertFalse((self.context / ".wheelhouse").exists())
        lock.write_bytes(issued)
        self.assertEqual(_HELPER["verify_release"](self.context)[1], issued)

    def _native_inputs(self):
        (self.context / "pyproject.toml").unlink()
        (self.context / "requirements.lock").unlink()
        directory = self.context / "models" / "selected_runner" / "runner"
        target = directory / "targets" / "cpu-x86_64"
        target.mkdir(parents=True)
        (directory / "build-requirements.lock").write_text(
            "setuptools==78.1.0 \\\n    --hash=sha256:" + "b" * 64 + "\n"
        )
        self.archive = self.cache / "antlr4-python3-runtime-4.9.3.tar.gz"
        self.archive.write_bytes(b"locked scientific source archive")
        (target / "requirements.lock").write_text(
            "antlr4-python3-runtime==4.9.3 \\\n    --hash=sha256:"
            + sha256(self.archive.read_bytes()).hexdigest()
            + "\ntorch==2.12.0+cpu \\\n    --hash=sha256:" + "c" * 64 + "\n"
        )

    def test_native_stages_selected_target_and_build_candidates_plus_source(self):
        self._native_inputs()
        (self.cache / "api_dependency-3.0-py3-none-any.whl").write_bytes(b"not needed by native runners")
        selected = (
            "setuptools-78.1.0-py3-none-any.whl",
            "torch-2.12.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl",
        )
        for name in selected:
            (self.cache / name).write_bytes(b"installer owns wheel hash and tag admission")
        for name in (
            "torch-2.12.0+cu130-cp312-cp312-manylinux_2_28_x86_64.whl",
            "unrelated_model-9.0-py3-none-any.whl",
        ):
            (self.cache / name).symlink_to(self.root / "missing")
        _HELPER["stage"](
            self.context, self.cache, runner="selected_runner", target="cpu-x86_64",
        )
        self.assertEqual(
            {path.name for path in (self.context / ".wheelhouse").iterdir()},
            {self.core.name, self.archive.name, *selected},
        )

    def test_native_rejects_changed_native_lock_before_staging(self):
        self._native_inputs()
        lock = self.context / "dependencies/provider-core-native.lock"
        issued = lock.read_bytes()
        lock.write_bytes(b"changed")
        with self.assertRaises(_HELPER["WheelStagingRefused"]):
            _HELPER["stage"](
                self.context, self.cache, runner="selected_runner", target="cpu-x86_64",
            )
        self.assertFalse((self.context / ".wheelhouse").exists())
        lock.write_bytes(issued)
        self.assertEqual(_HELPER["verify_release"](self.context, native=True)[1], issued)

    def test_native_source_must_match_its_captured_pin(self):
        self._native_inputs()
        self.archive.write_bytes(b"changed source bytes")
        with self.assertRaises(_HELPER["WheelStagingRefused"]):
            _HELPER["stage"](
                self.context, self.cache, runner="selected_runner", target="cpu-x86_64",
            )

    def test_dependency_reader_rejects_non_pin_inputs(self):
        for declaration in (
            "--index-url https://example.invalid", "-r other.lock",
            "package @ https://example.invalid/wheel.whl", "package==1; python_version>'3'",
        ):
            with self.subTest(declaration=declaration), self.assertRaises(
                _HELPER["WheelStagingRefused"],
            ):
                _HELPER["requirements"](declaration.encode())


class NativeSdkInstallationTests(unittest.TestCase):
    def test_conflicting_scientific_dependency_stops_before_pip(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "install.lock"
            lock.write_text("scientific-dependency==2.0\n")
            with patch.object(metadata, "version", return_value="1.0"), patch(
                "subprocess.run",
            ) as install, self.assertRaises(SystemExit) as raised:
                _INSTALLER["install"](lock, Path("/wheels"))
        install.assert_not_called()
        self.assertIn("scientific-dependency", str(raised.exception))
        self.assertIn("1.0", str(raised.exception))
        self.assertIn("2.0", str(raised.exception))

    def test_matching_and_missing_dependencies_still_use_offline_hash_admission(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "install.lock"
            lock.write_text("scientific-dependency==2.0\nprovider-core==0.2.1\n")
            with patch.object(metadata, "version", side_effect=(
                "2.0", metadata.PackageNotFoundError("provider-core"),
            )), patch("subprocess.run") as install:
                _INSTALLER["install"](lock, Path("/wheels"))
        self.assertEqual(install.call_count, 2)
        arguments = install.call_args_list[0].args[0]
        for option in ("--ignore-installed", "--no-index", "--require-hashes", "--no-deps", "--find-links=/wheels"):
            self.assertIn(option, arguments)
        self.assertEqual(install.call_args_list[1].args[0][-2:], ["pip", "check"])
        self.assertTrue(all(call.kwargs["check"] for call in install.call_args_list))
