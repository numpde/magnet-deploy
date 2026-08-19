"""Prove E02 release publication keeps its verified commit on cleanup failure."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
RENDER_RELEASE = REVIEWED_ROOT / "models/e_02_ch_nmrexp/render_release.sh"


class E02ReleasePublicationTests(unittest.TestCase):
    def test_predecessor_cleanup_failure_keeps_the_verified_new_release(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "repository"
            model_root = repository / "models/e_02_ch_nmrexp"
            runner_root = model_root / "runner"
            release = runner_root / "release"
            scripts = repository / "scripts"
            for directory in (release, scripts, model_root / "magnet"):
                directory.mkdir(parents=True, exist_ok=True)

            renderer = model_root / "render_release.sh"
            shutil.copyfile(RENDER_RELEASE, renderer)
            renderer.chmod(0o755)
            (runner_root / "release-resource.paths").write_text(
                "magnet/resource.txt\n", encoding="ascii"
            )
            resource = b"resource\n"
            new_checkpoint = b"new checkpoint\n"
            new_config = b"new config\n"
            (model_root / "magnet/resource.txt").write_bytes(resource)

            checkpoint = repository / "checkpoint.pt"
            config = repository / "config.yaml"

            shell_environment = repository / "shell-environment"
            shell_environment.write_text(
                "rm() {\n"
                "    for argument do\n"
                "        case $argument in\n"
                "            */runner/release.old)\n"
                "                if [ \"${FAIL_OLD_CLEANUP:-}\" = 1 ]; then\n"
                "                    return 91\n"
                "                fi\n"
                "                ;;\n"
                "        esac\n"
                "    done\n"
                "    command /bin/rm \"$@\"\n"
                "}\n"
                "mv() {\n"
                "    if [ \"$1\" = --no-copy ]; then shift; fi\n"
                "    command /bin/mv \"$@\"\n"
                "}\n",
                encoding="ascii",
            )

            environment = os.environ.copy()
            environment.update(
                {
                    "E02_CHECKPOINT_INPUT": str(checkpoint),
                    "E02_CHECKPOINT_INPUT_ORIGIN": "command line",
                    "E02_CONFIG_INPUT": str(config),
                    "E02_CONFIG_INPUT_ORIGIN": "command line",
                    "BASH_ENV": str(shell_environment),
                }
            )
            checkpoint.write_bytes(b"old checkpoint\n")
            config.write_bytes(b"old config\n")
            first = subprocess.run(
                ["/bin/bash", str(renderer), "--write"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            predecessor = {
                path.name: path.read_bytes() for path in release.iterdir()
            }

            checkpoint.write_bytes(new_checkpoint)
            config.write_bytes(new_config)
            environment["FAIL_OLD_CLEANUP"] = "1"
            result = subprocess.run(
                ["/bin/bash", str(renderer), "--write"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual((release / "checkpoint.pt").read_bytes(), new_checkpoint)
            self.assertEqual((release / "config.yaml").read_bytes(), new_config)
            verified = subprocess.run(
                [
                    "sha256sum",
                    "--check",
                    "--strict",
                    "--quiet",
                    "runner/release/artifacts.sha256",
                ],
                cwd=model_root,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(verified.returncode, 0, verified.stderr)
            old_release = runner_root / "release.old"
            self.assertEqual(
                {path.name: path.read_bytes() for path in old_release.iterdir()},
                predecessor,
            )
            self.assertIn(
                "could not remove previous E02 release",
                result.stderr,
            )


if __name__ == "__main__":
    unittest.main()
