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
        self.cache.mkdir()
        self.core = self.cache / "provider_core-0.2.0-py3-none-any.whl"
        self.core.write_bytes(b"synthetic wheel bytes")
        lock = b"provider-core==0.2.0\n"
        (self.context / "provider-core-install.lock").write_bytes(lock)
        (self.context / "requirements.lock").write_bytes(b"selected-dependency==1.0\n")
        (self.context / "pyproject.toml").write_text(
            '[project]\ndependencies = ["provider-core==0.2.0"]\n'
        )
        (self.context / "provider-core-release.json").write_text(json.dumps({
            "version": "0.2.0",
            "wheel_sha256": sha256(self.core.read_bytes()).hexdigest(),
            "install_lock_sha256": sha256(lock).hexdigest(),
        }))

    def test_stages_selected_candidates_without_opening_unrelated_cache_entries(self):
        selected = self.cache / "selected_dependency-1.0-py3-none-any.whl"
        selected.write_bytes(b"pip admits dependency hashes during installation")
        unrelated = self.cache / "unrelated_model-9.0-py3-none-any.whl"
        unrelated.symlink_to(self.root / "missing")
        _HELPER["stage"](self.context, self.cache)
        self.assertEqual(
            {path.name for path in (self.context / ".wheelhouse").iterdir()},
            {self.core.name, selected.name},
        )
        self.assertEqual((self.context / ".wheelhouse" / self.core.name).read_bytes(), self.core.read_bytes())

    def test_rejects_changed_core_bytes_before_build(self):
        self.core.write_bytes(b"different bytes")
        with self.assertRaisesRegex(_HELPER["WheelStagingRefused"], "staged core wheel"):
            _HELPER["stage"](self.context, self.cache)

    def test_rejects_changed_shared_lock_before_constraint_resolution(self):
        (self.context / "provider-core-install.lock").write_bytes(b"changed")
        with self.assertRaisesRegex(_HELPER["WheelStagingRefused"], "install lock"):
            _HELPER["verify_release"](self.context)
        self.assertFalse((self.context / ".wheelhouse").exists())

    def test_native_stages_only_sdk_closure_without_provider_project_inputs(self):
        (self.context / "pyproject.toml").unlink()
        (self.context / "requirements.lock").unlink()
        (self.cache / "unrelated_model-9.0-py3-none-any.whl").write_bytes(b"unrelated")
        _HELPER["stage"](self.context, self.cache, native=True)
        self.assertEqual(
            {path.name for path in (self.context / ".wheelhouse").iterdir()},
            {self.core.name},
        )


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
