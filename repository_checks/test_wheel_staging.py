"""Keep the shared cache outside the captured build except selected wheels."""

from hashlib import sha256
import json
from pathlib import Path
import runpy
import tempfile
import unittest


_HELPER = runpy.run_path("/reviewed-root/scripts/stage-wheels.py")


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
