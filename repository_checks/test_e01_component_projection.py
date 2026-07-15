from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
RENDERER = REVIEWED_ROOT / "models/e_01_jvae_nmrexp/runner/component_projection.py"


class ComponentProjectionTests(unittest.TestCase):
    def test_cpu_projection_is_current_and_canonical(self) -> None:
        module = _load_renderer()
        expected = module.render_projection(REVIEWED_ROOT, "cpu-x86_64")
        actual = (
            REVIEWED_ROOT
            / "models/e_01_jvae_nmrexp/runner/targets/cpu-x86_64/component.v1.json"
        )
        self.assertTrue(actual.is_file())
        self.assertFalse(actual.is_symlink())
        self.assertEqual(actual.read_bytes(), expected)


def _load_renderer():
    spec = importlib.util.spec_from_file_location("e01_component_projection", RENDERER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {RENDERER}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
