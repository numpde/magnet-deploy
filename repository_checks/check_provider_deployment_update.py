from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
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
            "image-operation-lock.sh",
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
        self.retire_log = self.root / "retire.log"
        (self.scripts / "retire-images.py").write_text(
            "import fcntl, os\n"
            "fd = os.open(os.getcwd(), os.O_RDONLY | os.O_DIRECTORY)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "with open(os.environ['FAKE_RETIRE_LOG'], 'a') as log: log.write('retire\\n')\n",
            encoding="utf-8",
        )
        fake_make = self.bin / "make"
        fake_make.write_text(
            "#!/usr/bin/env python3\n"
            "import fcntl, json, os, subprocess, sys, time\n"
            "fd = int(os.environ['IMAGE_OPERATION_HANDOFF_FD'])\n"
            "assert os.path.samefile(f'/proc/self/fd/{fd}', os.getcwd())\n"
            "probe = os.open(os.getcwd(), os.O_RDONLY | os.O_DIRECTORY)\n"
            "try:\n"
            "    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "except BlockingIOError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit(93)\n"
            "subprocess.run(['bash', '-c', 'source scripts/image-operation-lock.sh; retire_images_after_build \"$PWD\"'], check=True, pass_fds=(fd,))\n"
            "assert not os.path.exists(os.environ['FAKE_RETIRE_LOG'])\n"
            "if os.environ.get('MAKEFLAGS'):\n"
            "    raise SystemExit(91)\n"
            "if os.environ.get('MAKEOVERRIDES'):\n"
            "    raise SystemExit(92)\n"
            "if 'FAKE_MAKE_LOG' in os.environ:\n"
            "    with open(os.environ['FAKE_MAKE_LOG'], 'a', encoding='utf-8') as stream:\n"
            "        stream.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "target = sys.argv[-1]\n"
            "if target == 'provider/image/build':\n"
            "    if os.environ.get('FAKE_HOLD_BUILD'):\n"
            "        open(os.environ['FAKE_HOLD_BUILD'], 'w').close()\n"
            "        time.sleep(60)\n"
            "    raise SystemExit(int(os.environ.get('FAKE_BUILD_STATUS', '0')))\n"
            "if target == 'provider/deployment/up':\n"
            "    raise SystemExit(int(os.environ.get('FAKE_UP_STATUS', '0')))\n"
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
            FAKE_RETIRE_LOG=str(self.retire_log),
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
        self.assertEqual(self.retire_log.read_text(), "retire\n")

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
        self.assertFalse(self.retire_log.exists())

    def test_activation_failure_releases_handoff_without_retirement(self) -> None:
        environment = self._environment()
        environment["FAKE_UP_STATUS"] = "17"
        result = subprocess.run(
            ["bash", str(self.scripts / "provider-deployment-update.sh")],
            cwd=self.root, env=environment, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 17)
        self.assertFalse(self.retire_log.exists())
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)

    def test_real_nested_make_inherits_the_handoff_until_activation(self) -> None:
        child_makefile = self.root / "child.mk"
        child_makefile.write_text(
            "SHELL := /bin/bash\n"
            ".SHELLFLAGS := -eu -o pipefail -c\n"
            ".PHONY: provider/image/build provider/deployment/up\n"
            "provider/image/build provider/deployment/up:\n"
            "\t@source scripts/image-operation-lock.sh; "
            "hold_image_operation_lock \"$$PWD\"; "
            "image_operation_handoff_active \"$$PWD\"; "
            "retire_images_after_build \"$$PWD\"; "
            "test ! -e \"$$FAKE_RETIRE_LOG\"; printf '%s\\n' '$@' >> \"$$FAKE_CHILD_LOG\"\n",
            encoding="utf-8",
        )
        (self.bin / "make").write_text(
            '#!/bin/bash\nexec /usr/bin/make -f "$FAKE_CHILD_MAKEFILE" "$@"\n',
            encoding="utf-8",
        )
        environment = self._environment()
        environment.update(FAKE_CHILD_MAKEFILE=str(child_makefile), FAKE_CHILD_LOG=str(self.log))
        result = subprocess.run(
            ["bash", str(self.scripts / "provider-deployment-update.sh")],
            cwd=self.root, env=environment, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.log.read_text().splitlines(), ["provider/image/build", "provider/deployment/up"])
        self.assertEqual(self.retire_log.read_text(), "retire\n")

    def test_interrupted_build_releases_handoff_without_retirement(self) -> None:
        environment = self._environment()
        entered = self.root / "build-entered"
        environment["FAKE_HOLD_BUILD"] = str(entered)
        child = subprocess.Popen(
            ["bash", str(self.scripts / "provider-deployment-update.sh")], cwd=self.root,
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not entered.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(entered.exists(), "Build did not reach its held boundary")
            os.killpg(child.pid, signal.SIGTERM)
            child.communicate(timeout=5)
            self.assertNotEqual(child.returncode, 0)
            self.assertFalse(self.retire_log.exists())
            descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(descriptor)
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate(timeout=5)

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
