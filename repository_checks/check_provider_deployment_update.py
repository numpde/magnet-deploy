from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


_ROOT = Path(__file__).resolve().parents[1]


class ProviderDeploymentUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="magnet-provider-update-")
        self.root = Path(self.temporary.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        for name in (
            "operator-input.sh",
            "provider-product-admission.sh",
            "provider-deployment-update.sh",
            "toml-to-bash.py",
        ):
            shutil.copy2(_ROOT / "scripts" / name, self.scripts / name)

        targets = self.root / "config" / "deployments" / "demo"
        targets.mkdir(parents=True)
        (targets / "provider.toml").write_text('product_id = "proart"\n', encoding="utf-8")
        (targets / "deployment.toml").write_text(
            'schema_id = "magnet.provider.deployment.targets.v1"\nproduct_id = "proart"\n',
            encoding="utf-8",
        )
        product = self.root / "products" / "proart"
        product.mkdir(parents=True)
        (product / "provider-deployment.toml").write_text(
            'product_id = "proart"\n', encoding="utf-8"
        )

        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "make.jsonl"
        fake_make = self.bin / "make"
        fake_make.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if os.environ.get('MAKEFLAGS'):\n"
            "    raise SystemExit(91)\n"
            "if os.environ.get('MAKEOVERRIDES'):\n"
            "    raise SystemExit(92)\n"
            "if 'FAKE_MAKE_LOG' in os.environ:\n"
            "    with open(os.environ['FAKE_MAKE_LOG'], 'a', encoding='utf-8') as stream:\n"
            "        stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "target = sys.argv[-1]\n"
            "if target == 'provider/image/build':\n"
            "    raise SystemExit(int(os.environ.get('FAKE_BUILD_STATUS', '0')))\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        fake_make.chmod(0o755)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            PATH=f"{self.bin}{os.pathsep}{environment['PATH']}",
            FAKE_MAKE_LOG=str(self.log),
            MAKEFLAGS="--no-print-directory -j --jobserver-auth=3,4 -- DEPLOYMENT=demo DOCKER_CONTEXT=old WHEELHOUSE=stale",
            MAKEOVERRIDES="${-*-command-variables-*-}",
            DEPLOYMENT_INPUT_ORIGIN="command line",
            DEPLOYMENT_INPUT="demo",
            WHEELHOUSE_INPUT_ORIGIN="command line",
            WHEELHOUSE_INPUT="/cache/shared wheelhouse",
            MAGNET_DOCKER_ENDPOINT="unix:///selected/engine.sock",
        )
        return environment

    def _records(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def test_build_then_up_use_saved_product_and_same_selected_engine(self) -> None:
        result = subprocess.run(
            ["bash", str(self.scripts / "provider-deployment-update.sh")],
            cwd=self.root,
            env=self._environment(),
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        build, activate = self._records()
        endpoint = "MAGNET_DOCKER_ENDPOINT=unix:///selected/engine.sock"
        self.assertEqual(build[-1], "provider/image/build")
        self.assertEqual(activate[-1], "provider/deployment/up")
        self.assertIn(endpoint, build)
        self.assertIn(endpoint, activate)
        self.assertIn("PRODUCT=proart", build)
        self.assertIn("WHEELHOUSE=/cache/shared wheelhouse", build)
        self.assertIn("DEPLOYMENT=demo", activate)
        self.assertNotIn("PRODUCT=proart", activate)
        self.assertFalse(any("sha256:" in argument for argument in build + activate))

    def test_build_failure_prevents_activation_and_reports_that_boundary(self) -> None:
        environment = self._environment()
        environment["FAKE_BUILD_STATUS"] = "23"
        result = subprocess.run(
            ["bash", str(self.scripts / "provider-deployment-update.sh")],
            cwd=self.root,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 23)
        self.assertEqual(len(self._records()), 1)
        self.assertIn("image build failed", result.stderr)
        self.assertIn("deployment/up was not run", result.stderr)

    def test_missing_selected_endpoint_stops_before_build(self) -> None:
        environment = self._environment()
        environment.pop("MAGNET_DOCKER_ENDPOINT")
        result = subprocess.run(
            ["bash", str(self.scripts / "provider-deployment-update.sh")],
            cwd=self.root,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 2)
        self.assertEqual(self._records(), [])
        self.assertIn("selected local Docker context endpoint", result.stderr)

if __name__ == "__main__":
    unittest.main()
