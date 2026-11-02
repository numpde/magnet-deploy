"""The host maps IDs only from the exact live process created for the probe."""

from contextlib import redirect_stderr
from importlib.util import module_from_spec, spec_from_file_location
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch


_CHECKOUT_ROOT = Path("/reviewed-root") if Path("/reviewed-root/scripts/provider-container-id-map.py").is_file() else Path(__file__).resolve().parents[2]
_MODULE_PATH = _CHECKOUT_ROOT / "scripts/provider-container-id-map.py"
_SPEC = spec_from_file_location("provider_container_id_map", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
ID_MAP = module_from_spec(_SPEC)
_SPEC.loader.exec_module(ID_MAP)


class ProviderContainerIdMapTests(unittest.TestCase):
    def test_initial_namespace_guard_accepts_nsfs_descriptors_with_kernel_initial_inodes(self):
        with (
            patch.object(ID_MAP.os, "open", side_effect=(11, 12)) as open_namespace,
            patch.object(ID_MAP.fcntl, "ioctl", side_effect=(os.CLONE_NEWUSER, os.CLONE_NEWPID)) as namespace_type,
            patch.object(ID_MAP.os, "fstat", side_effect=(
                SimpleNamespace(st_ino=ID_MAP._INITIAL_USER_NAMESPACE_INODE),
                SimpleNamespace(st_ino=ID_MAP._INITIAL_PID_NAMESPACE_INODE),
            )),
            patch.object(ID_MAP.os, "close") as close_namespace,
        ):
            ID_MAP.require_initial_user_and_pid_namespaces()

        self.assertEqual([
            call("/proc/self/ns/user", os.O_RDONLY | os.O_CLOEXEC),
            call("/proc/self/ns/pid", os.O_RDONLY | os.O_CLOEXEC),
        ], open_namespace.call_args_list)
        namespace_type.assert_has_calls([
            call(11, ID_MAP._NS_GET_NSTYPE),
            call(12, ID_MAP._NS_GET_NSTYPE),
        ])
        close_namespace.assert_has_calls([call(11), call(12)])

    def test_initial_namespace_guard_rejects_nested_namespace_inode(self):
        cases = (
            ((os.CLONE_NEWUSER,), (1234,), "not in the initial user namespace"),
            (
                (os.CLONE_NEWUSER, os.CLONE_NEWUSER),
                (ID_MAP._INITIAL_USER_NAMESPACE_INODE, ID_MAP._INITIAL_PID_NAMESPACE_INODE),
                "not in the initial PID namespace",
            ),
        )
        for namespace_types, inodes, message in cases:
            with (
                self.subTest(namespace_types=namespace_types, inodes=inodes),
                patch.object(ID_MAP.os, "open", side_effect=(11, 12)),
                patch.object(ID_MAP.fcntl, "ioctl", side_effect=namespace_types),
                patch.object(ID_MAP.os, "fstat", side_effect=(
                    SimpleNamespace(st_ino=inodes[0]),
                    *([SimpleNamespace(st_ino=inodes[1])] if len(inodes) > 1 else []),
                )),
                patch.object(ID_MAP.os, "close") as close_namespace,
                self.assertRaisesRegex(ID_MAP.IdentityMapRejected, message),
            ):
                ID_MAP.require_initial_user_and_pid_namespaces()

            close_namespace.assert_has_calls([call(11)] if len(inodes) == 1 else [call(11), call(12)])

    def test_initial_namespace_guard_reports_unreadable_namespace_as_unverified(self):
        with (
            patch.object(ID_MAP.os, "open", side_effect=PermissionError),
            self.assertRaisesRegex(ID_MAP.IdentityMapRejected, "could not be verified"),
        ):
            ID_MAP.require_initial_user_and_pid_namespaces()

    def test_initial_namespace_cli_reports_refusal_without_private_details(self):
        error = io.StringIO()
        with patch.object(
            ID_MAP, "require_initial_user_and_pid_namespaces",
            side_effect=ID_MAP.IdentityMapRejected("the map reader is not in the initial user namespace"),
        ), redirect_stderr(error):
            status = ID_MAP.main(["require-initial-namespaces"])

        self.assertEqual(status, 2)
        self.assertIn("Cannot verify the selected-engine map reader's host namespaces", error.getvalue())
        self.assertIn("not in the initial user namespace", error.getvalue())

    def test_map_reader_refuses_unverified_caller_before_reading_probe(self):
        with (
            patch.object(
                ID_MAP, "require_initial_user_and_pid_namespaces",
                side_effect=ID_MAP.IdentityMapRejected("the map reader is not in the initial user namespace"),
            ),
            patch.object(ID_MAP, "_read_process_argument") as read_process,
            self.assertRaisesRegex(ID_MAP.IdentityMapRejected, "not in the initial user namespace"),
        ):
            ID_MAP.resolve_process_identity_map(
                Path("/unused"), 4242, "a" * 48,
                provider_uid=65532, provider_gid=65532,
                operator_uid=1000, operator_gid=1000,
            )

        read_process.assert_not_called()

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

            with patch.object(ID_MAP, "require_initial_user_and_pid_namespaces"):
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
            with (patch.object(ID_MAP, "require_initial_user_and_pid_namespaces"),
                  self.assertRaisesRegex(ID_MAP.IdentityMapRejected, "not the provider identity probe")):
                ID_MAP.resolve_process_identity_map(
                    Path(temporary), 4242, "b" * 48,
                    provider_uid=65532, provider_gid=65532,
                    operator_uid=1000, operator_gid=1000,
                )


if __name__ == "__main__":
    unittest.main()
