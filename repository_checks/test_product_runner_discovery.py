"""Each declared product contributes runner checks, without duplicate work."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
REPOSITORY = (
    REVIEWED_ROOT if (REVIEWED_ROOT / "Makefile").is_file()
    else Path(__file__).resolve().parents[1]
)


class ProductRunnerDiscoveryTests(unittest.TestCase):
    def test_each_product_adds_its_runner_and_shared_runners_are_checked_once(self):
        with tempfile.TemporaryDirectory(prefix="magnet-product-discovery-") as directory:
            root = Path(directory)
            scripts = (
                "check-product-runner-inputs.sh",
                "toml-to-bash.py",
                "provider-implementation-manifest.py",
                "operator-input.sh",
                "provider-product-admission.sh",
            )
            (root / "scripts").mkdir()
            for name in scripts:
                shutil.copyfile(REPOSITORY / "scripts" / name, root / "scripts" / name)

            implementations = (
                ("e01", "e_01_jvae_nmrexp"),
                ("g01", "g_01_nmr_forward"),
                ("future", "future_science"),
            )
            for implementation, runner in implementations:
                provider = root / "models" / runner / "provider"
                provider.mkdir(parents=True)
                (provider / "deployment.toml").write_text(
                    f'implementation_ref = "{implementation}"\nrunner_ref = "{runner}"\n'
                )
                runner_directory = provider.parent / "runner"
                runner_directory.mkdir()
                checker = runner_directory / "check-inputs.sh"
                checker.write_text(
                    "#!/bin/sh\n"
                    f"printf '%s\\n' '{runner}' >> \"$RUNNER_CHECK_LOG\"\n"
                )
                checker.chmod(0o755)

            products = {
                "default": ("e_01_jvae_nmrexp",),
                "g01_local": ("g_01_nmr_forward",),
                "proart": ("e_01_jvae_nmrexp", "g_01_nmr_forward"),
                "future": ("future_science",),
            }
            for product, members in products.items():
                directory = root / "products" / product
                directory.mkdir(parents=True)
                manifests = ", ".join(
                    f'"models/{runner}/provider/deployment.toml"' for runner in members
                )
                (directory / "provider-deployment.toml").write_text(
                    f'product_id = "{product}"\n'
                    f'implementation_manifests = [{manifests}]\n'
                )

            log = root / "called.txt"
            environment = os.environ.copy()
            environment["RUNNER_CHECK_LOG"] = str(log)

            def check(*selection):
                log.write_text("")
                return subprocess.run(
                    ["bash", str(root / "scripts/check-product-runner-inputs.sh"), *selection],
                    env=environment,
                    cwd=root,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    start_new_session=True,
                    timeout=10,
                    check=False,
                )

            result = check()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(runner for _, runner in implementations),
                sorted(log.read_text().splitlines()),
            )

            # The repository inventory and a particular product are distinct
            # scopes. A fixture/consumer checking runnerless (or one scientific
            # product) must not accidentally check unrelated products.
            result = check("--product", "g01_local")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(["g_01_nmr_forward"], log.read_text().splitlines())
            result = check("--product", "missing")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual("", log.read_text())
            self.assertIn("missing", result.stderr)
            (root / "products/g01_local/provider-deployment.toml").write_text(
                'product_id = "wrong_product"\n'
                'implementation_manifests = ["models/g_01_nmr_forward/provider/deployment.toml"]\n'
            )
            result = check("--product", "g01_local")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual("", log.read_text())
            self.assertIn("different product_id", result.stderr)


if __name__ == "__main__":
    unittest.main()
