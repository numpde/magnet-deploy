"""Consumer tests for the release-pinned linux-idmap adapter used by Magnet.

The actual shell function and shared IdMap core are exercised. Only the Docker
probe is substituted; its results are controlled, including uncertain retirement.
"""

import json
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
FUNCTION = re.search(r"(?ms)^selected_engine_identity_map\(\) \(\n.*?^\)\n", SOURCE)
assert FUNCTION is not None, "The provider lost its shared idmap adapter"

FAKE_PROBE = """
import json
import os
from pathlib import Path
from types import SimpleNamespace
from .core import IdMap, IdRange


class ResourceState:
    UNRESOLVED = 'uncertain-outcome'


class StepError(Exception):
    pass


class ProbeFailure(Exception):
    def __init__(self):
        super().__init__('probe retirement unconfirmed')
        self.retirement = SimpleNamespace(state=ResourceState.UNRESOLVED)
        self.problem = SimpleNamespace(category='timeout')

    def as_dict(self):
        return {'ok': False, 'state': ResourceState.UNRESOLVED,
                'problem': {'category': 'timeout', 'message': 'probe retirement unconfirmed'},
                'handle': {'endpoint': 'unix:///selected.sock', 'operation_token': 'fixture-token'}}


class ProbeRequest:
    def __init__(self, *, endpoint, image, interpreter, user_uid, user_gid):
        self.endpoint, self.image, self.interpreter = endpoint, image, interpreter
        self.user_uid, self.user_gid = user_uid, user_gid


def probe_identity(request, *, cancel):
    Path(os.environ['IDMAP_REQUEST_LOG']).write_text(json.dumps(vars(request)))
    mode = os.environ['IDMAP_MODE']
    if mode == 'uncertain':
        raise ProbeFailure()
    if mode == 'rootful':
        rows = [IdRange(0, 0, 1000000)]
    elif mode == 'unmapped':
        rows = [IdRange(0, 2000, 1), IdRange(1, 100000, 65536)]
    else:
        rows = [IdRange(0, 1000, 1), IdRange(1, 100000, 65536)]
    return SimpleNamespace(uid_map=IdMap(rows), gid_map=IdMap(rows))
"""


class SharedIdentityMappingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        package = self.root / "bootstrap/acquisition/linux_idmap"
        package.mkdir(parents=True)
        for name in ("__init__.py", "core.py"):
            shutil.copyfile(ROOT / "bootstrap/acquisition/linux_idmap" / name, package / name)
        (package / "probe.py").write_text(FAKE_PROBE)
        updater = self.root / "bootstrap/acquisition/acquisition_tool/source_update.py"
        updater.parent.mkdir()
        updater.write_text(
            "import os, sys\nsys.exit(1 if os.getenv('IDMAP_BAD_RELEASE') else 0)\n"
        )
        self.request_log = self.root / "probe-request.json"

    def run_map(self, mode="rootless", *, endpoint="unix:///selected.sock", bad_release=False,
                target_uid=65532, target_gid=65532):
        program = "\n".join((
            "set -euo pipefail",
            "repo_root=$1",
            "operator_uid=1000; operator_gid=1000; provider_secret_uid=65532",
            "MAGNET_DOCKER_ENDPOINT=$2",
            FUNCTION.group(),
            'selected_engine_identity_map "$3" "provider proof" "$operator_uid" "$operator_gid" "$4" "$5"',
        ))
        environment = os.environ.copy()
        environment.update(IDMAP_REQUEST_LOG=str(self.request_log), IDMAP_MODE=mode)
        if bad_release:
            environment["IDMAP_BAD_RELEASE"] = "1"
        return subprocess.run(
            ["bash", "-c", program, "bash", str(self.root), endpoint,
             "sha256:" + "a" * 64, str(target_uid), str(target_gid)],
            env=environment, capture_output=True, text=True, timeout=9, check=False,
        )

    def test_rootless_maps_fixture_writer_and_provider_acl_separately(self):
        result = self.run_map()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("0\t0\t165531\t165531", result.stdout.strip())
        request = json.loads(self.request_log.read_text())
        self.assertEqual(request["endpoint"], "unix:///selected.sock")
        self.assertEqual(request["image"], "sha256:" + "a" * 64)
        self.assertEqual(request["interpreter"], "/usr/local/bin/python3")
        self.assertEqual((request["user_uid"], request["user_gid"]), (0, 0))

    def test_test_base_uses_the_same_inverse_mapping(self):
        result = self.run_map(target_uid=0, target_gid=0)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("0\t0\t1000\t1000", result.stdout.strip())

    def test_rootful_preserves_ordinary_host_ids(self):
        result = self.run_map("rootful")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("1000\t1000\t65532\t65532", result.stdout.strip())

    def test_unmapped_operator_is_refused_without_authorizing_an_id(self):
        result = self.run_map("unmapped")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertIn("not mapped", result.stderr)

    def test_unconfirmed_probe_retirement_is_never_admitted(self):
        result = self.run_map("uncertain")
        self.assertEqual(3, result.returncode, result.stderr)
        self.assertEqual("", result.stdout)
        self.assertIn("uncertain-outcome", result.stderr)
        self.assertIn("fixture-token", result.stderr)

    def test_invalid_selected_endpoint_never_starts_probe(self):
        result = self.run_map(endpoint="tcp://remote.invalid:2376")
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertFalse(self.request_log.exists())

    def test_release_verification_failure_precedes_probe(self):
        result = self.run_map(bad_release=True)
        self.assertNotEqual(0, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertIn("release snapshot failed verification", result.stderr)
        self.assertFalse(self.request_log.exists())


if __name__ == "__main__":
    unittest.main()
