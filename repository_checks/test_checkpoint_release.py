"""Prove release wrapper projection, provenance, and cleanup commit certainty."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REVIEWED_ROOT = Path("/reviewed-root")
RENDER_RELEASE = REVIEWED_ROOT / "scripts/render-checkpoint-release.sh"

MODEL_WRAPPERS = {
    "E01": REVIEWED_ROOT / "models/e_01_jvae_nmrexp/render_release.sh",
    "E02": REVIEWED_ROOT / "models/e_02_ch_nmrexp/render_release.sh",
    "G01": REVIEWED_ROOT / "models/g_01_nmr_forward/render_release.sh",
}


class CheckpointReleasePublicationTests(unittest.TestCase):
    def test_model_wrappers_project_their_make_inputs(self) -> None:
        for (model_label, reviewed_wrapper) in MODEL_WRAPPERS.items():
            with self.subTest(model=model_label), tempfile.TemporaryDirectory() as temporary:
                repository = Path(temporary) / "repository"
                model_root = repository / "models" / model_label.lower()
                scripts = repository / "scripts"

                scripts.mkdir(parents=True)
                model_root.mkdir(parents=True)

                renderer = scripts / "render-checkpoint-release.sh"

                renderer.write_text(
                    "set -eu\n"
                    "printf '%s\\n' \"$CHECKPOINT_RELEASE_MODEL_LABEL\" "
                    "\"$CHECKPOINT_RELEASE_MODEL_ROOT\" "
                    "\"$CHECKPOINT_RELEASE_SOURCE_CHECKPOINT\" "
                    "\"$CHECKPOINT_RELEASE_SOURCE_CONFIG\" \"$1\" "
                    "> \"$CHECKPOINT_RELEASE_MODEL_ROOT/observed\"\n",
                    encoding="ascii",
                )

                wrapper = model_root / "render_release.sh"

                shutil.copyfile(reviewed_wrapper, wrapper)
                wrapper.chmod(0o755)

                checkpoint = repository / f"{model_label.lower()}.pt"
                config = repository / f"{model_label.lower()}.yaml"
                environment = os.environ.copy()

                environment.update(
                    {
                        f"{model_label}_CHECKPOINT_INPUT": str(checkpoint),
                        f"{model_label}_CHECKPOINT_INPUT_ORIGIN": "command line",
                        f"{model_label}_CONFIG_INPUT": str(config),
                        f"{model_label}_CONFIG_INPUT_ORIGIN": "command line",
                    }
                )

                result = subprocess.run(
                    ["/bin/bash", str(wrapper), "--write"],
                    check=False,
                    capture_output=True,
                    text=True,
                    env=environment,
                )

                self.assertEqual(result.returncode, 0, result.stderr)

                self.assertEqual(
                    (model_root / "observed").read_text(encoding="ascii").splitlines(),
                    [
                        model_label,
                        str(model_root),
                        str(checkpoint),
                        str(config),
                        "--write",
                    ],
                )

    def test_model_wrappers_reject_unowned_write_inputs(self) -> None:
        for (model_label, reviewed_wrapper) in MODEL_WRAPPERS.items():
            for unowned_input in ("CHECKPOINT", "CONFIG"):
                with (
                    self.subTest(model=model_label, unowned=unowned_input),
                    tempfile.TemporaryDirectory() as temporary,
                ):
                    repository = Path(temporary) / "repository"
                    model_root = repository / "models" / model_label.lower()
                    scripts = repository / "scripts"

                    scripts.mkdir(parents=True)
                    model_root.mkdir(parents=True)
                    marker = model_root / "publisher-entered"

                    (scripts / "render-checkpoint-release.sh").write_text(
                        'touch "$CHECKPOINT_RELEASE_MODEL_ROOT/publisher-entered"\n',
                        encoding="ascii",
                    )

                    wrapper = model_root / "render_release.sh"

                    shutil.copyfile(reviewed_wrapper, wrapper)
                    wrapper.chmod(0o755)
                    environment = os.environ.copy()

                    environment.update(
                        {
                            f"{model_label}_CHECKPOINT_INPUT": "/checkpoint.pt",
                            f"{model_label}_CHECKPOINT_INPUT_ORIGIN": "command line",
                            f"{model_label}_CONFIG_INPUT": "/config.yaml",
                            f"{model_label}_CONFIG_INPUT_ORIGIN": "command line",
                        }
                    )

                    environment[f"{model_label}_{unowned_input}_INPUT_ORIGIN"] = "environment"

                    result = subprocess.run(
                        ["/bin/bash", str(wrapper), "--write"],
                        check=False,
                        capture_output=True,
                        text=True,
                        env=environment,
                    )

                    self.assertEqual(result.returncode, 2)
                    self.assertFalse(marker.exists())

                    if model_label == "G01":
                        self.assertIn("Cannot write the G01 release", result.stderr)
                        self.assertIn(f"G01_{unowned_input}", result.stderr)
                        self.assertIn("make command line", result.stderr)

    def test_predecessor_cleanup_failure_keeps_the_verified_new_release(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "repository"
            model_root = repository / "models/fixture"
            runner_root = model_root / "runner"
            release = runner_root / "release"
            scripts = repository / "scripts"

            for directory in (release, scripts, model_root / "magnet"):
                directory.mkdir(parents=True, exist_ok=True)

            renderer = scripts / "render-checkpoint-release.sh"

            (repository / "make").mkdir()

            shutil.copyfile(
                REVIEWED_ROOT / "make/checkpoint_release.sh",
                repository / "make/checkpoint_release.sh",
            )

            subprocess.run(["git", "init", "-q", str(repository)], check=True)
            caller_pin_path = repository / "hub/release.json"

            caller_pin_path.parent.mkdir()
            shutil.copyfile(REVIEWED_ROOT / "hub/release.json", caller_pin_path)
            subprocess.run(["git", "-C", str(repository), "add", "--", "hub/release.json"], check=True)

            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repository),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "Fixture",
                ],
                check=True,
            )

            shutil.copyfile(RENDER_RELEASE, renderer)
            renderer.chmod(0o755)
            (runner_root / "release-resource.paths").write_text("magnet/resource.txt\n", encoding="ascii")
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
                    "CHECKPOINT_RELEASE_MODEL_LABEL": "fixture",
                    "CHECKPOINT_RELEASE_MODEL_ROOT": str(model_root),
                    "CHECKPOINT_RELEASE_SOURCE_CHECKPOINT": str(checkpoint),
                    "CHECKPOINT_RELEASE_SOURCE_CONFIG": str(config),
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
            self.assertEqual(release.stat().st_mode & 0o777, 0o755)

    def test_precommit_failures_restore_the_predecessor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            repository = Path(temporary) / "repository"
            model_root = repository / "models/fixture"
            runner_root = model_root / "runner"
            release = runner_root / "release"
            scripts = repository / "scripts"

            for directory in (release, scripts, model_root / "magnet"):
                directory.mkdir(parents=True, exist_ok=True)

            renderer = scripts / "render-checkpoint-release.sh"

            (repository / "make").mkdir()

            shutil.copyfile(
                REVIEWED_ROOT / "make/checkpoint_release.sh",
                repository / "make/checkpoint_release.sh",
            )

            subprocess.run(["git", "init", "-q", str(repository)], check=True)
            caller_pin_path = repository / "hub/release.json"

            caller_pin_path.parent.mkdir()
            shutil.copyfile(REVIEWED_ROOT / "hub/release.json", caller_pin_path)
            subprocess.run(["git", "-C", str(repository), "add", "--", "hub/release.json"], check=True)

            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repository),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "Fixture",
                ],
                check=True,
            )

            shutil.copyfile(RENDER_RELEASE, renderer)
            renderer.chmod(0o755)
            (runner_root / "release-resource.paths").write_text("magnet/resource.txt\n", encoding="ascii")
            (model_root / "magnet/resource.txt").write_bytes(b"resource\n")
            checkpoint = repository / "checkpoint.pt"
            config = repository / "config.yaml"
            shell_environment = repository / "shell-environment"

            shell_environment.write_text(
                "sha256sum() {\n"
                "    if [ \"${FAIL_RELEASE_VERIFY:-}\" = 1 ] && "
                "[ \"${1:-}\" = --check ]; then\n"
                "        return 1\n"
                "    fi\n"
                "    command /usr/bin/sha256sum \"$@\"\n"
                "}\n"
                "mv() {\n"
                "    if [ \"$1\" = --no-copy ]; then shift; fi\n"
                "    case ${1:-} in\n"
                "        *_prepare.in-progress/inputs/release)\n"
                "            if [ \"${FAIL_RELEASE_INSTALL:-}\" = 1 ] && "
                "[ \"${2:-}\" = \"$RELEASE_PATH\" ]; then\n"
                "                return 92\n"
                "            fi\n"
                "            ;;\n"
                "    esac\n"
                "    command /bin/mv \"$@\"\n"
                "    local fixture_mv_status=$?\n"
                "    case ${1:-} in\n"
                "        *_prepare.in-progress/inputs/release)\n"
                "            if [ \"${FAIL_AFTER_RELEASE_INSTALL:-}\" = 1 ] && "
                "[ \"${2:-}\" = \"$RELEASE_PATH\" ]; then\n"
                "                return 94\n"
                "            fi\n"
                "            ;;\n"
                "    esac\n"
                "    return \"$fixture_mv_status\"\n"
                "}\n",
                encoding="ascii",
            )

            environment = os.environ.copy()

            environment.update(
                {
                    "CHECKPOINT_RELEASE_MODEL_LABEL": "fixture",
                    "CHECKPOINT_RELEASE_MODEL_ROOT": str(model_root),
                    "CHECKPOINT_RELEASE_SOURCE_CHECKPOINT": str(checkpoint),
                    "CHECKPOINT_RELEASE_SOURCE_CONFIG": str(config),
                    "BASH_ENV": str(shell_environment),
                    "RELEASE_PATH": str(release),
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

            checkpoint.write_bytes(b"uninstalled checkpoint\n")
            config.write_bytes(b"uninstalled config\n")
            environment["FAIL_RELEASE_INSTALL"] = "1"

            failed_install = subprocess.run(
                ["/bin/bash", str(renderer), "--write"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(failed_install.returncode, 92, failed_install.stderr)
            self.assertEqual((release / "checkpoint.pt").read_bytes(), b"old checkpoint\n")
            self.assertEqual((release / "config.yaml").read_bytes(), b"old config\n")

            checkpoint.write_bytes(b"uncertain checkpoint\n")
            config.write_bytes(b"uncertain config\n")
            del environment["FAIL_RELEASE_INSTALL"]
            environment["FAIL_AFTER_RELEASE_INSTALL"] = "1"

            failed_after_install = subprocess.run(
                ["/bin/bash", str(renderer), "--write"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(failed_after_install.returncode, 94, failed_after_install.stderr)
            self.assertEqual((release / "checkpoint.pt").read_bytes(), b"old checkpoint\n")
            self.assertEqual((release / "config.yaml").read_bytes(), b"old config\n")

            checkpoint.write_bytes(b"unverified checkpoint\n")
            config.write_bytes(b"unverified config\n")
            del environment["FAIL_AFTER_RELEASE_INSTALL"]
            environment["FAIL_RELEASE_VERIFY"] = "1"

            failed = subprocess.run(
                ["/bin/bash", str(renderer), "--write"],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
            )

            self.assertEqual(failed.returncode, 2, failed.stderr)
            self.assertEqual((release / "checkpoint.pt").read_bytes(), b"old checkpoint\n")
            self.assertEqual((release / "config.yaml").read_bytes(), b"old config\n")


if __name__ == "__main__":
    unittest.main()
