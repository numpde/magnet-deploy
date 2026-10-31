"""The host maps IDs only from the exact live process created for the probe."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


_CHECKOUT_ROOT = Path("/reviewed-root") if Path("/reviewed-root/scripts/provider-container-id-map.py").is_file() else Path(__file__).resolve().parents[2]
_MODULE_PATH = _CHECKOUT_ROOT / "scripts/provider-container-id-map.py"
_SPEC = spec_from_file_location("provider_container_id_map", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
ID_MAP = module_from_spec(_SPEC)
_SPEC.loader.exec_module(ID_MAP)


class ProviderContainerIdMapTests(unittest.TestCase):
    def test_reads_start_time_from_bounded_proc_stat_with_parenthesized_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = Path(temporary) / "4242"
            process.mkdir()
            fields = ["0"] * 18 + ["987654"]
            (process / "stat").write_text(
                f"4242 (python (identity probe)) S {' '.join(fields)}\n",
                encoding="ascii",
            )

            self.assertEqual(ID_MAP.process_start_time(Path(temporary), 4242), (987654, b"S"))

    def test_process_retirement_accepts_disappearance_pid_reuse_and_zombie(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            missing = ID_MAP.IdentityMapRejected("gone")
            missing.__cause__ = FileNotFoundError()
            with patch.object(ID_MAP, "process_start_time", side_effect=missing):
                ID_MAP.require_process_retired(root, 4242, 7)
            with patch.object(ID_MAP, "process_start_time", return_value=(8, b"R")):
                ID_MAP.require_process_retired(root, 4242, 7)
            with patch.object(ID_MAP, "process_start_time", return_value=(7, b"Z")):
                ID_MAP.require_process_retired(root, 4242, 7)

    def test_process_retirement_refuses_same_live_pid_after_bound(self):
        with (
            patch.object(ID_MAP, "process_start_time", return_value=(7, b"S")),
            patch.object(ID_MAP.time, "monotonic", side_effect=(0.0, 6.0)),
            patch.object(ID_MAP.time, "sleep") as sleep,
        ):
            with self.assertRaisesRegex(ID_MAP.IdentityMapRejected, "remains after container removal"):
                ID_MAP.require_process_retired(Path("/unused"), 4242, 7)
        sleep.assert_not_called()

    def test_resolves_runtime_ids_and_host_operator_for_rootless_map(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = Path(temporary) / "4242"
            process.mkdir()
            token = "a" * 48
            (process / "cmdline").write_bytes(f"python3\0-c\0import time; time.sleep(60)\0{token}\0".encode())
            mapping = b"0 1000 1\n1 100000 65536\n"
            (process / "uid_map").write_bytes(mapping)
            (process / "gid_map").write_bytes(mapping)

            identities = ID_MAP.resolve_process_identity_map(
                Path(temporary), 4242, token,
                provider_uid=65532, provider_gid=65532,
                operator_uid=1000, operator_gid=1000,
            )

        self.assertEqual({
            "provider_host_uid": 165531,
            "provider_host_gid": 165531,
            "operator_container_uid": 0,
            "operator_container_gid": 0,
        }, identities)

    def test_rejects_missing_or_ambiguous_identity_mappings(self):
        mapping = ID_MAP.parse_id_map(b"0 1000 1\n1 100000 65536\n")
        for identity in (65537,):
            with self.subTest(identity=identity), self.assertRaises(ID_MAP.IdentityMapRejected):
                ID_MAP.namespace_to_host(mapping, identity)
        with self.assertRaises(ID_MAP.IdentityMapRejected):
            ID_MAP.parse_id_map(b"0 1000 2\n1 100001 2\n")

    def test_rejects_process_that_does_not_carry_probe_token(self):
        with tempfile.TemporaryDirectory() as temporary:
            process = Path(temporary) / "4242"
            process.mkdir()
            (process / "cmdline").write_bytes(b"python3\0unrelated\0")
            (process / "uid_map").write_bytes(b"0 1000 1\n1 100000 65536\n")
            (process / "gid_map").write_bytes(b"0 1000 1\n1 100000 65536\n")
            with self.assertRaisesRegex(ID_MAP.IdentityMapRejected, "not the provider identity probe"):
                ID_MAP.resolve_process_identity_map(
                    Path(temporary), 4242, "b" * 48,
                    provider_uid=65532, provider_gid=65532,
                    operator_uid=1000, operator_gid=1000,
                )


if __name__ == "__main__":
    unittest.main()
