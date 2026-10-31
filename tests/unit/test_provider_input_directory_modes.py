"""Published and removable input trees change directory modes, never file modes."""

from pathlib import Path
import os
import subprocess
import tempfile
import unittest


_CHECKOUT_ROOT = Path("/reviewed-root") if Path("/reviewed-root/scripts/provider-secret-access.sh").is_file() else Path(__file__).resolve().parents[2]
_ACCESS_SCRIPT = _CHECKOUT_ROOT / "scripts/provider-secret-access.sh"


class ProviderInputDirectoryModeTests(unittest.TestCase):
    def test_directory_mode_transitions_leave_private_file_modes_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            nested = root / "implementation" / "credentials"
            nested.mkdir(parents=True, mode=0o700)
            secret = nested / "private.json"
            secret.write_text("synthetic credential\n")
            secret.chmod(0o400)
            script = r'''
set -euo pipefail
source "$1"
provider_input_set_directory_tree_mode "$2" 0550
[[ "$(stat -c %a "$2")" == 550 ]]
[[ "$(stat -c %a "$2/implementation")" == 550 ]]
[[ "$(stat -c %a "$2/implementation/credentials")" == 550 ]]
[[ "$(stat -c %a "$2/implementation/credentials/private.json")" == 400 ]]
provider_input_set_directory_tree_mode "$2" u+rwx
[[ "$(stat -c %a "$2")" == 750 ]]
[[ "$(stat -c %a "$2/implementation/credentials/private.json")" == 400 ]]
'''
            subprocess.run(["bash", "-c", script, "provider-input-modes", str(_ACCESS_SCRIPT), str(root)], check=True)
            self.assertEqual(0o400, secret.stat().st_mode & 0o777)

    def test_directory_mode_transition_rejects_symlinked_subtree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            target.mkdir()
            (root / "linked").symlink_to(target, target_is_directory=True)
            script = r'''
source "$1"
if provider_input_set_directory_tree_mode "$2" 0550; then exit 2; fi
'''
            subprocess.run(["bash", "-c", script, "provider-input-modes", str(_ACCESS_SCRIPT), str(root)], check=True)
            self.assertEqual(0o777, (root / "linked").lstat().st_mode & 0o777)


if __name__ == "__main__":
    unittest.main()
