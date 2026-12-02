"""Prove source-closure replacement rollback and commit boundaries."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


RENDER_CLOSURE = Path("/reviewed-root/scripts/render-magnet-closure.sh")


class MagnetClosurePublicationTests(unittest.TestCase):
    def test_missing_wrapper_fetch_hint_fails_before_changing_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _ClosureFixture(Path(temporary))
            fixture.publish(b"old source\n")
            previous_manifest = fixture.source_manifest.read_bytes()
            for value in (None, ""):
                with self.subTest(value=value):
                    environment = fixture.environment_for(b"new source\n")
                    if value is None:
                        del environment["MAGNET_CLOSURE_FETCH_REF"]
                    else:
                        environment["MAGNET_CLOSURE_FETCH_REF"] = value
                    failed = fixture.run(environment)
                    self.assertEqual(failed.returncode, 1, failed.stderr)
                    for fact in ("MAGNET_CLOSURE_FETCH_REF", "source closure action", "model wrapper", "Git fetch ref"):
                        self.assertIn(fact, failed.stderr)
                    self.assertNotIn("new source", failed.stderr)
                    self.assertEqual(fixture.installed_source.read_bytes(), b"old source\n")
                    self.assertEqual(fixture.source_manifest.read_bytes(), previous_manifest)
                    self.assertFalse(fixture.fetch_attempts.exists())

    def test_missing_revision_uses_owned_fetch_hint_without_changing_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _ClosureFixture(Path(temporary))
            fixture.publish(b"old source\n")
            previous_manifest = fixture.source_manifest.read_bytes()
            environment = fixture.environment_for(b"new source\n")
            environment["MAGNET_CLOSURE_FETCH_REF"] = "serving-topic"
            environment["FAIL_REVISION_CHECK"] = "1"

            failed = fixture.run(environment)

            self.assertEqual(failed.returncode, 2, failed.stderr)
            self.assertIn("Pinned magnet revision is not available", failed.stderr)
            self.assertIn("intentionally networkless", failed.stderr)
            self.assertIn(
                f"git -C {shlex.quote(str(fixture.checkout))} fetch origin serving-topic",
                failed.stderr,
            )
            self.assertNotIn("fetch origin main", failed.stderr)
            self.assertFalse(fixture.fetch_attempts.exists())
            self.assertEqual(fixture.installed_source.read_bytes(), b"old source\n")
            self.assertEqual(fixture.source_manifest.read_bytes(), previous_manifest)

    def test_failed_first_install_leaves_no_partial_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _ClosureFixture(Path(temporary))
            environment = fixture.environment_for(b"uninstalled source\n")
            environment["FAIL_CLOSURE_INSTALL"] = "1"

            failed = fixture.run(environment)

            self.assertEqual(failed.returncode, 92, failed.stderr)
            self.assertFalse(fixture.destination.exists())
            self.assertFalse(fixture.source_manifest.exists())

    def test_preinstall_failure_restores_the_predecessor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _ClosureFixture(Path(temporary))
            fixture.publish(b"old source\n")

            environment = fixture.environment_for(b"uninstalled source\n")
            environment["FAIL_CLOSURE_INSTALL"] = "1"
            failed = fixture.run(environment)

            self.assertEqual(failed.returncode, 92, failed.stderr)
            self.assertEqual(fixture.installed_source.read_bytes(), b"old source\n")
            self.assertEqual(
                fixture.source_manifest.read_bytes(),
                _source_manifest(b"old source\n"),
            )

    def test_predecessor_cleanup_failure_keeps_the_committed_closure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _ClosureFixture(Path(temporary))
            fixture.publish(b"old source\n")

            environment = fixture.environment_for(b"new source\n")
            environment["FAIL_OLD_CLEANUP"] = "1"
            failed = fixture.run(environment)

            self.assertEqual(failed.returncode, 91, failed.stderr)
            self.assertEqual(fixture.installed_source.read_bytes(), b"new source\n")
            self.assertEqual(
                fixture.source_manifest.read_bytes(),
                _source_manifest(b"new source\n"),
            )

    def test_manifest_publication_uncertainty_is_completed_by_a_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _ClosureFixture(Path(temporary))
            fixture.publish(b"old source\n")

            environment = fixture.environment_for(b"new source\n")
            environment["FAIL_AFTER_CLOSURE_INSTALL"] = "1"
            failed = fixture.run(environment)

            self.assertEqual(failed.returncode, 94, failed.stderr)
            self.assertEqual(fixture.installed_source.read_bytes(), b"new source\n")
            self.assertEqual(
                fixture.source_manifest.read_bytes(),
                _source_manifest(b"old source\n"),
            )

            del environment["FAIL_AFTER_CLOSURE_INSTALL"]
            recovered = fixture.run(environment)

            self.assertEqual(recovered.returncode, 0, recovered.stderr)
            self.assertEqual(fixture.installed_source.read_bytes(), b"new source\n")
            self.assertEqual(
                fixture.source_manifest.read_bytes(),
                _source_manifest(b"new source\n"),
            )


class _ClosureFixture:
    def __init__(self, root: Path) -> None:
        scripts = root / "scripts"
        scripts.mkdir()
        (root / "make").mkdir()
        shutil.copyfile(RENDER_CLOSURE, scripts / RENDER_CLOSURE.name)
        shutil.copyfile(RENDER_CLOSURE.parent / "operator-git.sh", scripts / "operator-git.sh")
        (root / 'make/bootstrap/acquisition/tools/work.py').parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(RENDER_CLOSURE.parent.parent / "make/bootstrap/acquisition/tools/work.py", root / "make/bootstrap/acquisition/tools/work.py")
        self.renderer = scripts / RENDER_CLOSURE.name
        self.model_root = root / "model"
        self.checkout = root / "magnet"
        self.destination = self.model_root / "magnet"
        self.installed_source = self.destination / "resource.py"
        self.source_manifest = self.model_root / "magnet-closure.sha256"
        self.model_root.mkdir()
        self.checkout.mkdir()
        (self.model_root / "magnet_closure.paths").write_text(
            "resource.py\n", encoding="ascii"
        )
        self._git_source = root / "git-source"
        self.fetch_attempts = root / "git-fetch-attempts"
        self.shell_environment = root / "shell-environment"
        self.shell_environment.write_text(
            "git() {\n"
            "    for argument do\n"
            "        if [ \"$argument\" = fetch ]; then\n"
            "            printf 'attempted\\n' >> \"$FAKE_GIT_FETCH_ATTEMPTS\"\n"
            "        fi\n"
            "    done\n"
            "    [ \"$1\" = -C ] || return 2\n"
            "    shift 2\n"
            "    case \"$1 $2\" in\n"
            "    'rev-parse HEAD') printf '%040d\\n' 1 ;;\n"
            "    'rev-parse --git-dir') printf '.git\\n' ;;\n"
            "    'cat-file -e') [ \"${FAIL_REVISION_CHECK:-}\" != 1 ] ;;\n"
            "    'remote get-url') printf 'https://example.invalid/magnet.git\\n' ;;\n"
            "    'rev-parse --is-shallow-repository') printf 'false\\n' ;;\n"
            "    'ls-tree --full-tree')\n"
            "        printf '100644 blob fixture-oid\\tsrc/magnet/resource.py\\n'\n"
            "        ;;\n"
            "    'cat-file blob') cat \"$FAKE_GIT_SOURCE\" ;;\n"
            "    *) return 2 ;;\n"
            "    esac\n"
            "}\n"
            "mv() {\n"
            "    if [ \"$1\" = --no-copy ] || [ \"$1\" = -f ]; then shift; fi\n"
            "    case ${1:-} in\n"
            "        *_prepare.in-progress/inputs/magnet)\n"
            "            if [ \"${FAIL_CLOSURE_INSTALL:-}\" = 1 ] && "
            "[ \"${2:-}\" = \"$CLOSURE_DESTINATION\" ]; then\n"
            "                return 92\n"
            "            fi\n"
            "            ;;\n"
            "    esac\n"
            "    command /bin/mv \"$@\"\n"
            "    local fixture_mv_status=$?\n"
            "    case ${1:-} in\n"
            "        *_prepare.in-progress/inputs/magnet)\n"
            "            if [ \"${FAIL_AFTER_CLOSURE_INSTALL:-}\" = 1 ] && "
            "[ \"${2:-}\" = \"$CLOSURE_DESTINATION\" ]; then\n"
            "                return 94\n"
            "            fi\n"
            "            ;;\n"
            "    esac\n"
            "    return \"$fixture_mv_status\"\n"
            "}\n"
            "rm() {\n"
            "    for argument do\n"
            "        if [ \"$argument\" = \"$CLOSURE_DESTINATION.old\" ] && "
            "[ \"${FAIL_OLD_CLEANUP:-}\" = 1 ]; then\n"
            "            return 91\n"
            "        fi\n"
            "    done\n"
            "    command /bin/rm \"$@\"\n"
            "}\n",
            encoding="ascii",
        )

    def publish(self, source: bytes) -> None:
        result = self.run(self.environment_for(source))
        if result.returncode != 0:
            raise AssertionError(result.stderr)

    def environment_for(self, source: bytes) -> dict[str, str]:
        self._git_source.write_bytes(source)
        revision = hashlib.sha256(source).hexdigest()[:40]
        digest = hashlib.sha256(source).hexdigest()
        closure = f"100644 {digest} resource.py\n".encode("ascii")
        environment = os.environ.copy()
        environment.update(
            {
                "BASH_ENV": str(self.shell_environment),
                "CLOSURE_DESTINATION": str(self.destination),
                "FAKE_GIT_SOURCE": str(self._git_source),
                "FAKE_GIT_FETCH_ATTEMPTS": str(self.fetch_attempts),
                "MAGNET_CLOSURE_MODEL_LABEL": "fixture",
                "MAGNET_CLOSURE_MODEL_ROOT": str(self.model_root),
                "MAGNET_CLOSURE_REVISION": revision,
                "MAGNET_CLOSURE_FETCH_REF": "main",
                "MAGNET_CLOSURE_EXPECTED_SHA256": hashlib.sha256(
                    closure
                ).hexdigest(),
                "MAGNET_CLOSURE_EXPECTED_MANIFEST_SHA256": hashlib.sha256(
                    _source_manifest(source)
                ).hexdigest(),
                "MAGNET_CLOSURE_SOURCE_MANIFEST_PATH": str(self.source_manifest),
                "MAGNET_DIR": str(self.checkout),
            }
        )
        return environment

    def run(self, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/bash", str(self.renderer), "--write"],
            check=False,
            capture_output=True,
            text=True,
            env=environment,
        )


def _source_manifest(source: bytes) -> bytes:
    return f"{hashlib.sha256(source).hexdigest()}  magnet/resource.py\n".encode("ascii")


if __name__ == "__main__":
    unittest.main()
