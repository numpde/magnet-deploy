"""Check Magnet's admission of shared identity projections and retirement."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = (Path("/reviewed-root") if Path("/reviewed-root/scripts/operator-input.sh").is_file()
        else Path(__file__).resolve().parents[2])
SOURCE = (ROOT / "scripts/operator-input.sh").read_text()
FUNCTION = re.search(r"(?ms)^selected_engine_identity_map\(\) \{\n.*?^\}\n", SOURCE)
assert FUNCTION is not None


class SharedIdentityMappingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = self.root / "make/bootstrap/acquisition/acquisition_tool"
        owner.mkdir(parents=True)
        (owner / "source_update.py").write_text(
            "import os, sys\nsys.exit(1 if os.getenv('IDMAP_BAD_RELEASE') else 0)\n"
        )
        (owner / "owner.sh").write_text(r'''
acquisition_project_ids() {
    local -n output=$1
    printf '%s\n' "$@" > "$IDMAP_REQUEST_LOG"
    if [[ $IDMAP_RECEIPT == exact ]]; then printf 'retired\n' > "$5"; fi
    if [[ $IDMAP_RECEIPT == malformed ]]; then printf 'incomplete\n' > "$5"; fi
    output=(0 0 165531 165531)
    return "$IDMAP_STATUS"
}
''')
        self.request_log = self.root / "probe-request"

    def run_map(self, *, endpoint="unix:///selected.sock", status=0, receipt="exact", bad_release=False,
                cleanup_failure=False):
        program = "\n".join((
            "set -euo pipefail", "repo_root=$1", "MAGNET_DOCKER_ENDPOINT=$2",
            'rm() { if [[ $IDMAP_CLEANUP_FAILURE == yes ]]; then printf "fixture cleanup failed\\n" >&2; return 1; fi; command rm "$@"; }',
            FUNCTION.group(),
            "values=(unchanged retained)", "status=0",
            'selected_engine_identity_map values "$3" "provider proof" 1000 1000 65532 65532 || status=$?',
            'printf "%s %s\\n" "$status" "${values[*]}"',
        ))
        environment = os.environ.copy()
        environment.update(IDMAP_REQUEST_LOG=str(self.request_log), IDMAP_STATUS=str(status), IDMAP_RECEIPT=receipt,
                           IDMAP_CLEANUP_FAILURE="yes" if cleanup_failure else "no")
        if bad_release:
            environment["IDMAP_BAD_RELEASE"] = "1"
        return subprocess.run(
            ["bash", "-c", program, "bash", str(self.root), endpoint, "sha256:" + "a" * 64],
            env=environment, capture_output=True, text=True, timeout=9, check=False,
        )

    def test_selected_policy_and_ordered_mappings_are_forwarded(self):
        result = self.run_map()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("0 0 0 165531 165531\n", result.stdout)
        arguments = self.request_log.read_text().splitlines()
        self.assertEqual(["identity_values", "4", "unix:///selected.sock", "sha256:" + "a" * 64], arguments[:4])
        self.assertEqual([
            "--interpreter", "/usr/local/bin/python3", "--user-uid", "0", "--user-gid", "0",
            "--memory-bytes", "67108864", "--pids-limit", "16", "--nano-cpus", "1000000000",
            "--map", "uid", "inverse", "1000", "--map", "gid", "inverse", "1000",
            "--map", "uid", "forward", "65532", "--map", "gid", "forward", "65532",
        ], arguments[5:])

    def test_failure_and_unconfirmed_retirement_never_replace_output(self):
        for status, receipt, expected in ((2, "exact", 2), (130, "exact", 130),
                                           (0, "absent", 2), (129, "absent", 129),
                                           (130, "absent", 130), (143, "absent", 143), (0, "malformed", 2)):
            with self.subTest(status=status, receipt=receipt):
                result = self.run_map(status=status, receipt=receipt)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(f"{expected} unchanged retained\n", result.stdout)
                if receipt == "absent":
                    self.assertIn("retirement is unconfirmed", result.stderr)
                    evidence = Path(self.request_log.read_text().splitlines()[4]).parent
                    self.assertFalse(evidence.exists())
                if receipt == "malformed":
                    evidence = Path(self.request_log.read_text().splitlines()[4]).parent
                    self.assertIn(str(evidence), result.stderr)
                    (evidence / "retired").unlink()
                    evidence.rmdir()

    def test_receipt_directory_cleanup_failure_preserves_primary_status(self):
        for status, expected in ((0, 2), (2, 2), (129, 129), (130, 130), (143, 143)):
            with self.subTest(status=status):
                result = self.run_map(status=status, cleanup_failure=True)
                evidence = Path(self.request_log.read_text().splitlines()[4]).parent
                self.addCleanup(shutil.rmtree, evidence, ignore_errors=True)
                self.assertEqual(f"{expected} unchanged retained\n", result.stdout)
                self.assertIn("fixture cleanup failed", result.stderr)
                self.assertTrue((evidence / "retired").is_file())

    def test_invalid_endpoint_or_release_never_starts_probe(self):
        for endpoint, bad_release in (("tcp://remote.invalid:2376", False), ("unix:///selected.sock", True)):
            with self.subTest(endpoint=endpoint, bad_release=bad_release):
                self.request_log.unlink(missing_ok=True)
                result = self.run_map(endpoint=endpoint, bad_release=bad_release)
                self.assertEqual("2 unchanged retained\n", result.stdout)
                self.assertFalse(self.request_log.exists())


if __name__ == "__main__":
    unittest.main()
