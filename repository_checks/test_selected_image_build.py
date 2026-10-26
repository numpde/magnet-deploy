"""Offline build ownership and integration checks; no native services run here."""

from importlib.util import module_from_spec, spec_from_file_location
from contextlib import redirect_stderr
import io
import json
import copy
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch


_SPEC = spec_from_file_location("selected_image_build", "/reviewed-root/scripts/selected-image-build.py")
_BUILD = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_BUILD)
_POLICY = b'schema_id = "magnet.image-build.v1"\napparmor_profile = "rootlesskit"\n'
_TOKEN = "a" * 32
_IMAGE = "sha256:" + "1" * 64
_CID = "2" * 64
_PRIVATE = "private-policy-value-marker"


class SelectedImageBuildAdmissionTests(unittest.TestCase):
    def test_policy_admits_named_profile_not_literal_override(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.toml"
            policy.write_bytes(_POLICY)
            self.assertEqual(_BUILD.read_host_policy(policy), "rootlesskit")
            for name in ("unconfined", "../profile", "profile with spaces", "", "x" * 129):
                policy.write_bytes(_POLICY.replace(b"rootlesskit", name.encode()))
                with self.subTest(profile=name), self.assertRaises(_BUILD.BuildError):
                    _BUILD.read_host_policy(policy)

    def test_policy_rejects_schema_encoding_size_and_unknown_keys_without_disclosure(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.toml"
            for raw in (b"", b"x" * 8193, b"\xff", b"broken=" + _PRIVATE.encode(),
                        _POLICY + b'interface = "eth0"\n', _POLICY.replace(b"magnet.image-build.v1", b"other"),
                        b'schema_id="magnet.image-build.v1"\napparmor_profile=1'):
                policy.write_bytes(raw)
                with self.subTest(raw=raw[:16]), self.assertRaises(_BUILD.BuildError) as caught:
                    _BUILD.read_host_policy(policy)
                self.assertNotIn(_PRIVATE, str(caught.exception))
                self.assertIsNone(caught.exception.__cause__)
            policy.write_bytes(_POLICY + b"#" + b" " * (8192 - len(_POLICY) - 1))
            self.assertEqual(_BUILD.read_host_policy(policy), "rootlesskit")

    def test_policy_rejects_symlink_nonregular_foreign_owner_and_writable_file(self):
        before = set(os.listdir("/proc/self/fd"))
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.toml"
            target = Path(directory) / "target.toml"
            target.write_bytes(_POLICY)
            policy.symlink_to(target)
            with self.assertRaises(_BUILD.BuildError):
                _BUILD.read_host_policy(policy)
            policy.unlink()
            policy.mkdir()
            with self.assertRaises(_BUILD.BuildError):
                _BUILD.read_host_policy(policy)
            policy.rmdir()
            policy.write_bytes(_POLICY)
            policy.chmod(0o666)
            with self.assertRaises(_BUILD.BuildError):
                _BUILD.read_host_policy(policy)
            policy.chmod(0o600)
            with patch.object(_BUILD.os, "getuid", return_value=os.getuid() + 1), self.assertRaises(_BUILD.BuildError):
                _BUILD.read_host_policy(policy)
        self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_policy_inspection_failure_closes_descriptor_without_disclosure(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.toml"
            policy.write_bytes(_POLICY)
            before = set(os.listdir("/proc/self/fd"))
            with patch.object(_BUILD.os, "fstat", side_effect=OSError(_PRIVATE)), self.assertRaises(_BUILD.BuildError) as caught:
                _BUILD.read_host_policy(policy)
            self.assertNotIn(_PRIVATE, str(caught.exception))
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_docker_environment_excludes_ambient_proxy_context_and_credentials(self):
        with patch.dict(os.environ, {"HTTP_PROXY": _PRIVATE, "DOCKER_CONTEXT": _PRIVATE,
                                    "DOCKER_AUTH_CONFIG": _PRIVATE, "BUILDX_BUILDER": _PRIVATE}):
            environment = _BUILD.docker_environment(home="/real/home", docker_path=Path("/op/bin"),
                docker_config=Path("/op/docker"), buildx_config=Path("/op/buildx"), endpoint="unix:///var/run/docker.sock")
        self.assertEqual(environment, {"HOME": "/real/home", "PATH": "/op/bin", "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8", "DOCKER_HOST": "unix:///var/run/docker.sock",
            "DOCKER_CONFIG": "/op/docker", "BUILDX_CONFIG": "/op/buildx"})
        for endpoint in ("", "tcp://localhost:2375", "unix://relative", "unix:///socket\x00"):
            with self.subTest(endpoint=endpoint), self.assertRaises(_BUILD.BuildError):
                _BUILD.docker_environment(home="/real/home", docker_path=Path("/op/bin"),
                    docker_config=Path("/op/docker"), buildx_config=Path("/op/buildx"), endpoint=endpoint)

    def test_cache_identity_uses_physical_checkout_operator_engine_and_builder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            key = _BUILD.cache_key(root, "engine-one")
            self.assertEqual(key, _BUILD.cache_key(alias, "engine-one"))
            self.assertNotEqual(key, _BUILD.cache_key(root, "engine-two"))
            with patch.object(_BUILD.os, "getuid", return_value=os.getuid() + 1):
                self.assertNotEqual(key, _BUILD.cache_key(root, "engine-one"))
            with patch.object(_BUILD, "BUILDER_IMAGE", "different-admitted-digest"):
                self.assertNotEqual(key, _BUILD.cache_key(root, "engine-one"))
            with patch.object(_BUILD, "PLATFORM", "linux/arm64"):
                self.assertNotEqual(key, _BUILD.cache_key(root, "engine-one"))

    def test_unit_collision_and_old_generation_cannot_authorize_stop(self):
        start = ["/op/first/helper.py", "worker", _TOKEN]
        stop = ["/op/first/helper.py", "cleanup", _TOKEN]
        _BUILD.require_unit_owner(observed_start=start, observed_stop=stop, expected_start=start, expected_stop=stop)
        for observed_start, observed_stop in (([], []), (start, []), ([], stop),
                (["/op/second/helper.py", "worker", "b" * 32], stop),
                (start, ["/op/first/helper.py", "cleanup", "b" * 32])):
            with self.subTest(start=observed_start, stop=observed_stop), self.assertRaises(_BUILD.BuildError):
                _BUILD.require_unit_owner(observed_start=observed_start, observed_stop=observed_stop,
                    expected_start=start, expected_stop=stop)
        with self.assertRaises(_BUILD.BuildError):
            _BUILD.require_unit_owner(observed_start=[], observed_stop=[], expected_start=[], expected_stop=[])

    def test_fence_persists_identity_and_blocks_next_operation_even_without_container(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = Path(directory) / "cache-fence.json"
            _BUILD.record_cache_mutation(fence, operation=_TOKEN, mutation="create", image_id=_IMAGE)
            self.assertEqual(json.loads(fence.read_bytes()), {"operation": _TOKEN, "mutation": "create", "image_id": _IMAGE})
            self.assertEqual(fence.stat().st_mode & 0o777, 0o600)
            for mutation in ("create", "remove"):
                with self.subTest(mutation=mutation), self.assertRaises(_BUILD.BuildError):
                    _BUILD.record_cache_mutation(fence, operation="b" * 32, mutation=mutation, image_id=_IMAGE)
            self.assertEqual(json.loads(fence.read_bytes())["operation"], _TOKEN)

    def test_predispatch_fence_persistence_failure_rolls_back_and_permits_retry(self):
        for failures in ([OSError(_PRIVATE), None], [None, OSError(_PRIVATE), None]):
            with self.subTest(failures=failures), tempfile.TemporaryDirectory() as directory:
                fence = Path(directory) / "cache-fence.json"
                before = set(os.listdir("/proc/self/fd"))
                with patch.object(_BUILD.os, "fsync", side_effect=failures), self.assertRaises(_BUILD.BuildError) as caught:
                    _BUILD.record_cache_mutation(fence, operation=_TOKEN, mutation="remove", image_id=_IMAGE)
                self.assertNotIn(_PRIVATE, str(caught.exception))
                self.assertIn("preparatory fence was removed", str(caught.exception))
                self.assertIn("request was not sent", str(caught.exception))
                self.assertFalse(fence.exists())
                self.assertEqual(set(os.listdir("/proc/self/fd")), before)
                _BUILD.record_cache_mutation(fence, operation="b" * 32, mutation="create", image_id=_IMAGE)


class SelectedImageBuildCommandTests(unittest.TestCase):
    def run_child(self, directory, program, *, capture=False, timeout=5):
        return _BUILD.run_native([sys.executable, "-c", program], environment={"PATH": "/usr/bin:/bin"},
            directory=directory, log=directory / "command.log", operation="test command",
            timeout_seconds=timeout, capture_output=capture)

    def test_success_drains_capped_log_and_closes_descriptors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = set(os.listdir("/proc/self/fd"))
            with patch.object(_BUILD, "MAX_COMMAND_LOG_BYTES", 256):
                self.assertEqual(self.run_child(root, "import os; os.write(1, b'x' * 65536)"), b"")
            self.assertEqual((root / "command.log").stat().st_size, 256)
            self.assertEqual((root / "command.log").stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_capture_returns_complete_evidence_or_rejects_truncated_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.run_child(root, "print('complete evidence')", capture=True), b"complete evidence\n")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(_BUILD, "MAX_COMMAND_RESULT_BYTES", 128), self.assertRaises(_BUILD.BuildError) as caught:
                self.run_child(root, "import os; os.write(1, b'x' * 65536)", capture=True)
            self.assertIn("truncated output was not admitted", str(caught.exception))

    def test_native_failure_keeps_private_output_out_of_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = set(os.listdir("/proc/self/fd"))
            with self.assertRaises(_BUILD.BuildError) as caught:
                self.run_child(root, f"import sys; print({_PRIVATE!r}); sys.exit(7)")
            self.assertNotIn(_PRIVATE, str(caught.exception))
            self.assertIn(_PRIVATE, (root / "command.log").read_text())
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_eof_before_child_exit_does_not_bypass_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = set(os.listdir("/proc/self/fd"))
            started = time.monotonic()
            with self.assertRaises(_BUILD.BuildError) as caught:
                self.run_child(root, "import os,time; os.close(1); os.close(2); time.sleep(60)", timeout=0.1)
            self.assertIn("deadline elapsed", str(caught.exception))
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_exhausted_budget_cannot_dispatch_a_native_command(self):
        with tempfile.TemporaryDirectory() as directory:
            before = set(os.listdir("/proc/self/fd"))
            with patch.object(_BUILD.subprocess, "Popen") as spawn, self.assertRaises(_BUILD.BuildError) as caught:
                self.run_child(Path(directory), "raise SystemExit(0)", timeout=0)
            spawn.assert_not_called()
            self.assertIn("deadline elapsed", str(caught.exception))
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_failed_leader_and_held_pipe_both_retire_surviving_descendant(self):
        for inherited_pipe in (False, True):
            with self.subTest(inherited_pipe=inherited_pipe), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                redirection = "" if inherited_pipe else ",stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL"
                program = ("import subprocess,sys; "
                    "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']" + redirection + "); "
                    "print(child.pid,flush=True); sys.exit(7)")
                # Startup scheduling is outside this retirement assertion;
                # use the normal command budget before inspecting its PID.
                with self.assertRaises(_BUILD.BuildError):
                    self.run_child(root, program)
                pid = int((root / "command.log").read_text().strip())
                state = Path(f"/proc/{pid}/stat")
                def is_retired():
                    try:
                        return state.read_text().split()[2] == "Z"
                    except (FileNotFoundError, ProcessLookupError):
                        return True

                deadline = time.monotonic() + 1
                while not is_retired() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(is_retired())

    def test_existing_log_cannot_be_overwritten_or_start_a_child(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "command.log"
            log.write_bytes(b"existing evidence")
            with patch.object(_BUILD.subprocess, "Popen") as spawn, self.assertRaises(_BUILD.BuildError):
                self.run_child(root, "raise SystemExit(0)")
            spawn.assert_not_called()
            self.assertEqual(log.read_bytes(), b"existing evidence")

    def test_pipe_close_failure_cannot_retire_an_already_reaped_group(self):
        spawn = _BUILD.subprocess.Popen

        def failing_pipe(*args, **kwargs):
            process = spawn(*args, **kwargs)
            original = process.stdout
            process.stdout = Mock(wraps=original)

            def close_then_fail():
                original.close()
                raise OSError(_PRIVATE)

            process.stdout.close.side_effect = close_then_fail
            return process

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(_BUILD.subprocess, "Popen", side_effect=failing_pipe), \
                    patch.object(_BUILD, "retire_client", wraps=_BUILD.retire_client) as retire, \
                    self.assertRaises(_BUILD.BuildError) as caught:
                self.run_child(Path(directory), "print('done')")
            self.assertEqual(retire.call_count, 1)
            self.assertNotIn(_PRIVATE, str(caught.exception))
            self.assertIn("pipe cleanup failed", str(caught.exception))

    def test_timeout_retirement_and_pipe_failures_all_survive(self):
        real_spawn, real_retire = _BUILD.subprocess.Popen, _BUILD.retire_client
        retirement = OSError(_PRIVATE)
        closure = OSError(_PRIVATE)

        def failing_pipe(*args, **kwargs):
            process = real_spawn(*args, **kwargs)
            original = process.stdout
            process.stdout = Mock(wraps=original)

            def close_then_fail():
                original.close()
                raise closure

            process.stdout.close.side_effect = close_then_fail
            return process

        def retire_then_fail(process, **kwargs):
            real_retire(process, **kwargs)
            raise retirement

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(_BUILD.subprocess, "Popen", side_effect=failing_pipe), \
                    patch.object(_BUILD, "retire_client", side_effect=retire_then_fail), \
                    self.assertRaises(BaseExceptionGroup) as caught:
                self.run_child(Path(directory), "import time; time.sleep(60)", timeout=0.1)
        primary, client, pipe = caught.exception.exceptions
        self.assertIn("deadline elapsed", str(primary))
        self.assertIs(client.__cause__, retirement)
        self.assertIs(pipe.__cause__, closure)
        output = io.StringIO()
        with redirect_stderr(output):
            self.assertEqual(_BUILD.report_failure(caught.exception), 2)
        self.assertNotIn(_PRIVATE, output.getvalue())
        self.assertIn("termination could not be confirmed", output.getvalue())
        self.assertIn("pipe cleanup failed", output.getvalue())


class SelectedImageBuildBuilderAcquisitionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.build = _BUILD.NativeBuild(self.root, {
            "checkout": str(self.root), "engine_id": "engine-one", "token": _TOKEN,
            "home": str(self.root), "podman_binary": "/usr/bin/podman",
        }, "worker")
        self.image = {"Id": "1" * 64, "Os": "linux", "Architecture": "amd64",
                      "Config": {"User": "1000:1000"}}
        self.cached = True
        imported = copy.deepcopy(self.image)
        imported["Id"] = _IMAGE
        imported["Config"].update({"Entrypoint": ["rootlesskit", "buildkitd"],
                                   "Volumes": {"/home/user/.local/share/buildkit": {}}})
        self.build.command = Mock(side_effect=self.native_command)
        self.build.docker = Mock(side_effect=[b"", json.dumps([imported]).encode()])
        policy = patch.object(_BUILD, "anonymous_registry_policy")
        policy.start()
        self.addCleanup(policy.stop)

    def native_command(self, argv, operation, **kwargs):
        if argv[2] == "images":
            return _IMAGE.encode() if self.cached else b""
        if argv[2] == "pull":
            return b""
        if argv[2:4] == ["image", "inspect"]:
            return json.dumps([self.image]).encode()
        if argv[2] == "save":
            (self.root / "builder.tar").write_bytes(b"fixture archive")
            return b""
        self.fail(f"Unexpected native command: {argv}")

    def test_cached_builder_is_verified_and_imported_without_pulling(self):
        self.assertEqual(self.build.acquire_builder(), _IMAGE)
        lookup, inspect, save = self.build.command.call_args_list
        self.assertEqual(lookup.args[0], ["/usr/bin/podman", "--remote=false", "images", "--quiet", _BUILD.BUILDER_IMAGE])
        self.assertEqual(inspect.args[0], ["/usr/bin/podman", "--remote=false", "image", "inspect", _BUILD.BUILDER_IMAGE])
        self.assertEqual(save.args[0][-1], _IMAGE)
        self.assertEqual(self.build.docker.call_args_list[1].args, ("image", "inspect", _IMAGE))
        self.assertFalse((self.root / "builder.tar").exists())

    def test_absent_builder_is_pulled_from_the_pinned_source_before_verification(self):
        self.cached = False
        self.assertEqual(self.build.acquire_builder(), _IMAGE)
        lookup, pull, inspect, save = self.build.command.call_args_list
        self.assertEqual(pull.args[0], ["/usr/bin/podman", "--remote=false", "pull",
            "--quiet", "--platform", _BUILD.PLATFORM, "--tls-verify=true",
            "--authfile", str(self.root / "auth.json"), "--cert-dir", str(self.root / "certs"),
            _BUILD.BUILDER_IMAGE])
        self.assertEqual(inspect.args[0], ["/usr/bin/podman", "--remote=false", "image", "inspect", _BUILD.BUILDER_IMAGE])

    def test_invalid_local_image_is_rejected_before_docker_import(self):
        self.image["Config"]["User"] = "0:0"
        with self.assertRaises(_BUILD.BuildError):
            self.build.acquire_builder()
        self.assertEqual(self.build.command.call_count, 2)
        self.build.docker.assert_not_called()

    def test_lookup_or_inspection_failure_does_not_pull(self):
        failure = _BUILD.BuildError("fixture: local image storage failed")
        for command in ("images", "image"):
            def fail_local_command(argv, operation, **kwargs):
                if argv[2] == command:
                    raise failure
                return self.native_command(argv, operation, **kwargs)

            self.build.command.reset_mock()
            self.build.command.side_effect = fail_local_command
            with self.subTest(command=command), self.assertRaises(_BUILD.BuildError) as caught:
                self.build.acquire_builder()
            self.assertIs(caught.exception, failure)
            self.assertFalse(any(call.args[0][2] == "pull" for call in self.build.command.call_args_list))
            self.build.docker.assert_not_called()

    def test_failed_pull_stops_acquisition(self):
        failure = _BUILD.BuildError("fixture: native acquisition failed")
        self.build.command.side_effect = [b"", failure]
        with self.assertRaises(_BUILD.BuildError) as caught:
            self.build.acquire_builder()
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.build.command.call_count, 2)
        self.build.docker.assert_not_called()


class SelectedImageBuildManagerTests(unittest.TestCase):
    def command(self, argv):
        return {"type": "a(sasbttttuii)", "data": [[argv[0], argv, False, 0, 0, 0, 0, 0, 0, 0]]}

    def test_native_argv_is_preserved_without_shell_splitting(self):
        argv = ["/usr/bin/python3", "/private operation/helper.py", "cleanup", _TOKEN]
        self.assertEqual(_BUILD.decode_unit_command(json.dumps(self.command(argv)).encode()), argv)

    def test_invalid_signature_cardinality_fields_and_duplicate_keys_cannot_authorize_stop(self):
        valid = self.command(["/usr/bin/python3", "/operation/helper.py", "worker", _TOKEN])
        candidates = [b"bad json" + _PRIVATE.encode(), b'{"type":"wrong","type":"a(sasbttttuii)","data":[]}',
            json.dumps({"type": "wrong", "data": valid["data"]}).encode(),
            json.dumps({"type": valid["type"], "data": []}).encode(),
            json.dumps({"type": valid["type"], "data": valid["data"] * 2}).encode()]
        for index, replacement in ((0, "/different/executable"), (1, []), (1, ["/usr/bin/python3", 3]),
                                   (2, 0), (3, False), (4, 0.5), (9, "0")):
            message = self.command(["/usr/bin/python3", "worker"])
            message["data"][0][index] = replacement
            candidates.append(json.dumps(message).encode())
        message = self.command(["/usr/bin/python3", "worker"])
        message["data"][0].pop()
        candidates.append(json.dumps(message).encode())
        for raw in candidates:
            with self.subTest(raw=raw[:24]), self.assertRaises(_BUILD.BuildError) as caught:
                _BUILD.decode_unit_command(raw)
            self.assertNotIn(_PRIVATE, str(caught.exception))
            self.assertIn("No stop was requested", str(caught.exception))


class SelectedImageBuildFenceRollbackTests(unittest.TestCase):

    def test_predispatch_rollback_failure_does_not_claim_fence_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = Path(directory) / "cache-fence.json"
            before = set(os.listdir("/proc/self/fd"))
            with patch.object(_BUILD.os, "fsync", side_effect=OSError(_PRIVATE)), \
                    patch.object(Path, "unlink", side_effect=OSError(_PRIVATE)), \
                    self.assertRaises(_BUILD.BuildError) as caught:
                _BUILD.record_cache_mutation(fence, operation=_TOKEN, mutation="remove", image_id=_IMAGE)
            self.assertNotIn(_PRIVATE, str(caught.exception))
            self.assertIn("removal could not be confirmed", str(caught.exception))
            self.assertTrue(fence.exists())
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)
            with self.assertRaises(_BUILD.BuildError):
                _BUILD.record_cache_mutation(fence, operation="b" * 32, mutation="create", image_id=_IMAGE)

    def test_predispatch_directory_cleanup_failure_reports_uncertainty_after_unlink(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = Path(directory) / "cache-fence.json"
            before = set(os.listdir("/proc/self/fd"))
            with patch.object(_BUILD.os, "fsync", side_effect=[None, OSError(_PRIVATE), OSError(_PRIVATE)]), \
                    self.assertRaises(_BUILD.BuildError) as caught:
                _BUILD.record_cache_mutation(fence, operation=_TOKEN, mutation="remove", image_id=_IMAGE)
            self.assertIn("removal could not be confirmed", str(caught.exception))
            self.assertNotIn(_PRIVATE, str(caught.exception))
            self.assertFalse(fence.exists())
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_predispatch_rollback_never_deletes_foreign_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = Path(directory) / "cache-fence.json"
            before = set(os.listdir("/proc/self/fd"))

            def replace_before_failure(fd):
                fence.unlink()
                fence.write_bytes(b"foreign-fence")
                raise OSError(_PRIVATE)

            with patch.object(_BUILD.os, "fsync", side_effect=replace_before_failure), self.assertRaises(_BUILD.BuildError) as caught:
                _BUILD.record_cache_mutation(fence, operation=_TOKEN, mutation="remove", image_id=_IMAGE)
            self.assertIn("removal could not be confirmed", str(caught.exception))
            self.assertEqual(fence.read_bytes(), b"foreign-fence")
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_invalid_internal_mutation_cannot_create_fence(self):
        with tempfile.TemporaryDirectory() as directory:
            fence = Path(directory) / "cache-fence.json"
            for operation, mutation in (("bad-token", "create"), (_TOKEN, "prune")):
                with self.assertRaises(_BUILD.BuildError):
                    _BUILD.record_cache_mutation(fence, operation=operation, mutation=mutation, image_id=_IMAGE)
                self.assertFalse(fence.exists())


class SelectedImageBuilderCacheTests(unittest.TestCase):
    def retire_record(self):
        return {"operation": _TOKEN, "mutation": "retired", "image_id": _IMAGE, "container_id": _CID}

    def test_complete_lifecycle_keeps_one_fence_then_publishes_retirement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = root / "retired.json"
            before = set(os.listdir("/proc/self/fd"))
            cache = _BUILD.BuilderCache(root / "cache", _TOKEN)
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)
            with cache:
                cache.begin(_IMAGE)
                self.assertNotIn("container_id", cache.read())
                cache.acknowledge_creation(_CID)
                cache.acknowledge_creation(_CID)
                self.assertEqual(cache.read()["container_id"], _CID)
                cache.begin_removal(_CID)
                cache.begin_removal(_CID)
                self.assertEqual(cache.read()["mutation"], "remove")
                cache.finish_removal(_CID, receipt, image_id=_IMAGE)
                self.assertIsNone(cache.read())
                self.assertEqual(json.loads(receipt.read_bytes()), self.retire_record())
            self.assertTrue((root / "cache/lease").exists())
            self.assertEqual(set(os.listdir("/proc/self/fd")), before)

    def test_separate_open_descriptors_contend_and_reuse_the_same_lease_inode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "cache"
            with _BUILD.BuilderCache(root, _TOKEN):
                inode = (root / "lease").stat().st_ino
                before = set(os.listdir("/proc/self/fd"))
                with self.assertRaises(_BUILD.BuildError):
                    with _BUILD.BuilderCache(root, "b" * 32):
                        self.fail("A concurrent cache owner acquired the lease")
                self.assertEqual(set(os.listdir("/proc/self/fd")), before)
            with _BUILD.BuilderCache(root, "b" * 32):
                self.assertEqual((root / "lease").stat().st_ino, inode)

    def test_replaced_lease_cannot_authorize_a_cache_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "cache"
            with _BUILD.BuilderCache(root, _TOKEN) as cache:
                (root / "lease").unlink()
                (root / "lease").touch(mode=0o600)
                with self.assertRaises(_BUILD.BuildError):
                    cache.begin(_IMAGE)
                self.assertFalse((root / "fence.json").exists())

    def test_foreign_or_malformed_journal_never_authorizes_a_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _BUILD.BuilderCache(root / "cache", _TOKEN) as cache:
                cache.begin(_IMAGE)
                fence = root / "cache/fence.json"
                valid = json.loads(fence.read_bytes())
                cases = [{**valid, "operation": "b" * 32}, {**valid, "mutation": []},
                         {**valid, "mutation": "remove"}, {**valid, "image_id": _PRIVATE},
                         {**valid, "container_id": "bad-id"}, {**valid, "unexpected": True}]
                for value in cases:
                    fence.write_text(json.dumps(value))
                    with self.subTest(record=value), self.assertRaises(_BUILD.BuildError) as caught:
                        cache.read()
                    self.assertNotIn(_PRIVATE, str(caught.exception))
                    self.assertEqual(json.loads(fence.read_bytes()), value)

    def test_create_without_admitted_cid_cannot_be_retired_from_absence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with _BUILD.BuilderCache(root / "cache", _TOKEN) as cache:
                cache.begin(_IMAGE)
                with self.assertRaises(_BUILD.BuildError):
                    cache.finish_removal(_CID, root / "retired.json", image_id=_IMAGE)
                self.assertNotIn("container_id", cache.read())
                cache.acknowledge_creation(_CID)
                with self.assertRaises(_BUILD.BuildError):
                    cache.acknowledge_creation("3" * 64)
                with self.assertRaises(_BUILD.BuildError):
                    cache.begin_removal("3" * 64)

    def test_atomic_update_failure_preserves_blocking_old_or_updated_state(self):
        for after_replace in (False, True):
            with self.subTest(after_replace=after_replace), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                with _BUILD.BuilderCache(root / "cache", _TOKEN) as cache:
                    cache.begin(_IMAGE)
                    failure = patch.object(_BUILD.os, "fsync", side_effect=[None, OSError(_PRIVATE)]) if after_replace \
                        else patch.object(_BUILD.os, "replace", side_effect=OSError(_PRIVATE))
                    with failure, self.assertRaises(_BUILD.BuildError) as caught:
                        cache.acknowledge_creation(_CID)
                    self.assertNotIn(_PRIVATE, str(caught.exception))
                    self.assertEqual(cache.read().get("container_id"), _CID if after_replace else None)
                    self.assertEqual(list((root / "cache").glob(".fence.*")), [])
                    with self.assertRaises(_BUILD.BuildError):
                        cache.begin(_IMAGE)
                    cache.acknowledge_creation(_CID)

    def test_retired_transition_and_link_publication_can_be_replayed(self):
        for fail_parent_sync in (False, True):
            with self.subTest(fail_parent_sync=fail_parent_sync), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                receipt = root / "retired.json"
                with _BUILD.BuilderCache(root / "cache", _TOKEN) as cache:
                    cache.begin(_IMAGE)
                    cache.acknowledge_creation(_CID)
                    cache.begin_removal(_CID)
                    failure = patch.object(_BUILD.os, "fsync", side_effect=[None, None, None, OSError(_PRIVATE)]) if fail_parent_sync \
                        else patch.object(_BUILD.os, "link", side_effect=OSError(_PRIVATE))
                    with failure, self.assertRaises(_BUILD.BuildError):
                        cache.finish_removal(_CID, receipt, image_id=_IMAGE)
                    self.assertEqual(cache.read()["mutation"], "retired")
                    self.assertEqual(receipt.exists(), fail_parent_sync)
                    with self.assertRaises(_BUILD.BuildError):
                        cache.begin_removal(_CID)
                    cache.finish_removal(_CID, receipt, image_id=_IMAGE)
                    self.assertIsNone(cache.read())

    def test_post_unlink_durability_failure_recovers_from_exact_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = root / "retired.json"
            with _BUILD.BuilderCache(root / "cache", _TOKEN) as cache:
                cache.begin(_IMAGE)
                cache.acknowledge_creation(_CID)
                cache.begin_removal(_CID)
                with patch.object(_BUILD.os, "fsync", side_effect=[None, None, None, None, OSError(_PRIVATE)]), \
                        self.assertRaises(_BUILD.BuildError) as caught:
                    cache.finish_removal(_CID, receipt, image_id=_IMAGE)
                self.assertIn("retirement was confirmed", str(caught.exception))
                self.assertIsNone(cache.read())
                self.assertEqual(json.loads(receipt.read_bytes()), self.retire_record())
                with patch.object(_BUILD.os, "fsync", side_effect=[None, None, OSError(_PRIVATE)]), \
                        self.assertRaises(_BUILD.BuildError):
                    cache.finish_removal(_CID, receipt, image_id=_IMAGE)
                self.assertEqual(json.loads(receipt.read_bytes()), self.retire_record())
                cache.finish_removal(_CID, receipt, image_id=_IMAGE)

    def test_conflicting_receipt_keeps_retired_fence_and_foreign_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = root / "retired.json"
            receipt.write_text(json.dumps({**self.retire_record(), "image_id": "sha256:" + "4" * 64}))
            receipt.chmod(0o600)
            with _BUILD.BuilderCache(root / "cache", _TOKEN) as cache:
                cache.begin(_IMAGE)
                cache.acknowledge_creation(_CID)
                cache.begin_removal(_CID)
                with self.assertRaises(_BUILD.BuildError):
                    cache.finish_removal(_CID, receipt, image_id=_IMAGE)
                self.assertEqual(cache.read()["mutation"], "retired")
                self.assertEqual(json.loads(receipt.read_bytes())["image_id"], "sha256:" + "4" * 64)


class SelectedImageBuildIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.checkout = Path(self.temporary.name) / "checkout"
        self.root = self.checkout / "state/image-builds" / ("operation." + _TOKEN)
        self.root.mkdir(parents=True, mode=0o700)
        self.capture = Path(self.temporary.name) / "capture"
        self.capture.mkdir(mode=0o700)
        info = self.capture.stat()
        self.plan = {"token": _TOKEN, "checkout": str(self.checkout), "capture": str(self.capture),
            "capture_device": info.st_dev, "capture_inode": info.st_ino, "engine_id": "engine-one",
            "interface": "fixture0", "apparmor_profile": "rootlesskit", "docker_host": "unix:///var/run/docker.sock",
            "home": self.temporary.name, "docker_binary": "/usr/bin/docker", "podman_binary": "/usr/bin/podman",
            "python_binary": sys.executable, "build_argv": ["--pull", "--platform", "linux/amd64", str(self.capture)],
            "timeout_seconds": 600}
        self.calls = []
        self.present = False
        self.mode = "success"
        self.group = "/user.slice/user-1000.slice/user@1000.service/app.slice/magnet-image-build-" + _TOKEN + ".service"
        self.factory = self.fake_native_build()

    def fake_native_build(self):
        fixture = self

        class FakeNativeBuild(_BUILD.NativeBuild):
            def check_engine(self):
                fixture.calls.append("engine")

            def start_proxy(self):
                fixture.calls.append("proxy start")

            def close_proxy(self):
                fixture.calls.append("proxy close")

            def acquire_builder(self):
                return _IMAGE

            def prepare_volume(self):
                fixture.calls.append("volume")

            def admit_container(self, reference, image_id):
                fixture.calls.append(("admit", reference, image_id))
                return _CID

            def build(self, cid):
                _BUILD.write_new_record(self.root / "result.json", {"operation": _TOKEN, "image_id": _IMAGE})

            def docker(self, *argv, **kwargs):
                fixture.calls.append(argv)
                if argv[0] == "create":
                    fixture.present = True
                    return _CID.encode()
                if argv[0] == "rm":
                    fixture.present = False
                if argv[:2] == ("container", "ls"):
                    return _CID.encode() if fixture.present else b""
                return b""

            def command(self, argv, operation, **kwargs):
                fixture.calls.append(tuple(argv))
                if argv[0] == "/usr/bin/systemd-run":
                    if fixture.mode == "success":
                        _BUILD.run_worker(self.root, self.plan)
                    elif fixture.mode == "unknown":
                        raise _BUILD.BuildError("fixture: launch receipt lost")
                    else:
                        _BUILD.cleanup_worker(self.root, self.plan)
                    return b""
                if argv[0] == "/usr/bin/systemctl":
                    if fixture.mode == "stop failure":
                        raise _BUILD.BuildError("fixture: stop failed")
                    _BUILD.cleanup_worker(self.root, self.plan)
                    return b""
                if fixture.mode == "unknown":
                    raise _BUILD.BuildError("fixture: manager identity unavailable")
                name = argv[-1]
                if "GetUnit" in argv:
                    message = {"type": "o", "data": ["/org/freedesktop/systemd1/unit/fixture"]}
                elif name in {"ExecStart", "ExecStopPost"}:
                    start, stop = _BUILD.unit_commands(self.root, self.plan)
                    command = start if name == "ExecStart" else stop
                    if fixture.mode == "foreign":
                        command[-1] = "/foreign-operation"
                    message = {"type": "a(sasbttttuii)", "data": [[command[0], command, False, 0, 0, 0, 0, 0, 0, 0]]}
                else:
                    # Resource-control properties live on Service, not Unit;
                    # accepting only names would conceal native API mismatches.
                    expected = "org.freedesktop.systemd1.Unit" if name == "ActiveState" else "org.freedesktop.systemd1.Service"
                    fixture.assertEqual(argv[-2], expected)
                    values = {"MainPID": ("u", 0), "ExecMainPID": ("u", 8123),
                        "ExecMainExitTimestampMonotonic": ("t", 12), "ExecMainCode": ("i", os.CLD_EXITED),
                        "ExecMainStatus": ("i", 0 if fixture.mode == "success" else 1),
                        "ControlGroup": ("s", fixture.group), "ActiveState": ("s", "failed")}
                    signature, value = values[name]
                    message = {"type": signature, "data": value}
                return json.dumps(message).encode()

        return FakeNativeBuild

    def cache(self):
        return _BUILD.BuilderCache(self.root.parent / ("cache." + _BUILD.cache_key(self.checkout, "engine-one")), _TOKEN)

    def test_complete_worker_cleanup_join_and_capture_disposal(self):
        with patch.object(_BUILD, "NativeBuild", self.factory):
            self.assertEqual(_BUILD.launch_operation(self.root, self.plan), _IMAGE)
        self.assertFalse(self.present)
        with self.cache() as cache:
            self.assertIsNone(cache.read())
        self.assertEqual(_BUILD.require_retirement_receipt(self.root, _TOKEN)["container_id"], _CID)
        self.assertEqual(_BUILD.read_private_record(self.root / "joined.json")["retirement"], "stop_joined")
        self.assertTrue(any(isinstance(call, tuple) and call[-1] == "MainPID" for call in self.calls))
        self.assertFalse(any(isinstance(call, tuple) and call[-1] == "ExecMainPID" for call in self.calls))
        _BUILD.finish_operation(self.root, self.plan)
        self.assertFalse(self.capture.exists())
        self.assertFalse(self.root.exists())

    def test_real_proxy_publishes_readiness_and_is_retired_without_external_traffic(self):
        _BUILD.shutil.copyfile("/reviewed-root/scripts/image-build-proxy.py", self.root / "proxy.py")
        plan = {**self.plan, "interface": "lo"}
        build = _BUILD.NativeBuild(self.root, plan, "real-proxy")
        try:
            build.start_proxy()
            process = build.proxy
            self.assertRegex(build.proxy_values["HTTPS_PROXY"], r"^http://127\.0\.0\.1:[0-9]{1,5}$")
        finally:
            build.close_proxy()
        self.assertIsNotNone(process.returncode)
        self.assertIsNone(build.proxy)

    def test_reservation_reconciliation_joins_frozen_unit_without_rerunning_work(self):
        self.mode, self.group = "early failure", ""
        with self.cache() as cache:
            cache.reserve()
        _BUILD.write_new_record(self.root / "cleanup-complete.json", {"operation": _TOKEN})
        with patch.object(_BUILD, "NativeBuild", self.factory), patch.object(_BUILD, "run_worker") as worker:
            _BUILD.reconcile_operation(self.root, self.plan)
            worker.assert_not_called()
        with self.cache() as cache:
            self.assertIsNone(cache.read())
        self.assertEqual(_BUILD.require_retirement_receipt(self.root, _TOKEN)["outcome"], "no_builder")
        self.assertTrue((self.root / "joined.json").exists())
        self.assertTrue(self.capture.exists())
        self.assertFalse((self.root / "result.json").exists())

    def test_reconciliation_refuses_unknown_foreign_or_unstoppable_units(self):
        for mode in ("unknown", "foreign", "stop failure"):
            with self.subTest(mode=mode):
                self.mode, self.group = mode, ""
                with self.cache() as cache:
                    if cache.read() is None:
                        cache.reserve()
                receipt = self.root / "cleanup-complete.json"
                if not receipt.exists():
                    _BUILD.write_new_record(receipt, {"operation": _TOKEN})
                with patch.object(_BUILD, "NativeBuild", self.factory), self.assertRaises(_BUILD.BuildError):
                    _BUILD.reconcile_operation(self.root, self.plan)
                with self.cache() as cache:
                    self.assertEqual(cache.read()["mutation"], "reserved")
                self.assertFalse((self.root / "joined.json").exists())
                self.assertTrue(self.capture.exists())

    def test_reconciliation_refuses_an_unresolved_container_journal(self):
        with self.cache() as cache:
            cache.reserve()
            cache.begin(_IMAGE)
        with patch.object(_BUILD, "NativeBuild", self.factory), self.assertRaises(_BUILD.BuildError):
            _BUILD.reconcile_operation(self.root, self.plan)
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "/usr/bin/systemctl" for call in self.calls))
        with self.cache() as cache:
            self.assertEqual(cache.read()["mutation"], "create")

    def test_early_failure_with_already_empty_cgroup_retires_reservation(self):
        self.mode, self.group = "early failure", ""
        with patch.object(_BUILD, "NativeBuild", self.factory), self.assertRaises(_BUILD.BuildError) as caught:
            _BUILD.launch_operation(self.root, self.plan)
        self.assertIn("did not complete successfully", str(caught.exception))
        self.assertEqual(_BUILD.require_retirement_receipt(self.root, _TOKEN),
            {"operation": _TOKEN, "mutation": "retired", "outcome": "no_builder"})
        self.assertEqual(_BUILD.read_private_record(self.root / "joined.json")["retirement"], "already_retired")
        self.assertTrue(self.capture.exists())
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "create" for call in self.calls))

    def test_unknown_dispatch_never_infers_join_or_deletes_capture(self):
        self.mode = "unknown"
        with patch.object(_BUILD, "NativeBuild", self.factory), self.assertRaises(BaseExceptionGroup) as caught:
            _BUILD.launch_operation(self.root, self.plan)
        self.assertIn("launch receipt lost", str(caught.exception.exceptions[0]))
        self.assertIn("manager identity unavailable", str(caught.exception.exceptions[1]))
        with self.cache() as cache:
            self.assertEqual(cache.read(), {"operation": _TOKEN, "mutation": "reserved"})
        self.assertFalse((self.root / "joined.json").exists())
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "/usr/bin/systemctl" for call in self.calls))
        self.assertTrue(self.capture.exists())

    def test_worker_failure_and_proxy_retirement_failure_both_survive(self):
        with self.cache() as cache:
            cache.reserve()
        primary, cleanup = _BUILD.BuildError("fixture: acquisition failed"), _BUILD.BuildError("fixture: proxy retirement failed")
        with patch.object(_BUILD, "NativeBuild", self.factory), \
                patch.object(self.factory, "acquire_builder", side_effect=primary), \
                patch.object(self.factory, "close_proxy", side_effect=cleanup), self.assertRaises(BaseExceptionGroup) as caught:
            _BUILD.run_worker(self.root, self.plan)
        self.assertEqual(caught.exception.exceptions, (primary, cleanup))
        self.assertFalse((self.root / "result.json").exists())
        self.assertFalse((self.root / "joined.json").exists())

    def test_known_worker_failure_survives_service_retirement_failure(self):
        self.mode, self.group = "early failure", ""
        cleanup = _BUILD.BuildError("fixture: service retirement could not be confirmed")
        with patch.object(_BUILD, "NativeBuild", self.factory), \
                patch.object(_BUILD, "retire_service", side_effect=cleanup), self.assertRaises(BaseExceptionGroup) as caught:
            _BUILD.launch_operation(self.root, self.plan)
        self.assertIn("termination code=1, status=1", str(caught.exception.exceptions[0]))
        self.assertIs(caught.exception.exceptions[1], cleanup)
        self.assertFalse((self.root / "joined.json").exists())
        self.assertTrue(self.capture.exists())

    def test_nested_failure_projection_preserves_cancellation_without_private_native_text(self):
        for cancellation, status in ((KeyboardInterrupt(), 130), (SystemExit(7), 7)):
            failure = BaseExceptionGroup("private group " + _PRIVATE, [cancellation,
                ExceptionGroup("private nested " + _PRIVATE, [OSError(_PRIVATE), _BUILD.BuildError("Cannot retire the fixture builder: its state is unknown.")])])
            output = io.StringIO()
            with redirect_stderr(output):
                self.assertEqual(_BUILD.report_failure(failure), status)
            self.assertNotIn(_PRIVATE, output.getvalue())
            self.assertIn("state is unknown", output.getvalue())

    def test_failed_create_intent_cannot_dispatch_create(self):
        with self.cache() as cache:
            cache.reserve()
        with patch.object(_BUILD, "NativeBuild", self.factory), \
                patch.object(_BUILD.BuilderCache, "begin", side_effect=_BUILD.BuildError("fixture: intent persistence failed")), \
                self.assertRaises(_BUILD.BuildError):
            _BUILD.run_worker(self.root, self.plan)
        self.assertIn("proxy close", self.calls)
        self.assertFalse(any(isinstance(call, tuple) and call[0] == "create" for call in self.calls))

    def test_empty_cache_needs_own_retirement_before_cleanup_completion(self):
        for receipt in (None, {"operation": "b" * 32, "mutation": "retired", "outcome": "no_builder"}):
            with self.subTest(receipt=receipt):
                if receipt is not None:
                    _BUILD.write_new_record(self.root / "retired.json", receipt)
                with patch.object(_BUILD, "NativeBuild", self.factory), self.assertRaises((OSError, _BUILD.BuildError)):
                    _BUILD.cleanup_worker(self.root, self.plan)
                self.assertFalse((self.root / "cleanup-complete.json").exists())
                (self.root / "retired.json").unlink(missing_ok=True)

    def test_replayed_cleanup_checks_exact_builder_absence(self):
        with patch.object(_BUILD, "NativeBuild", self.factory):
            _BUILD.launch_operation(self.root, self.plan)
            _BUILD.cleanup_worker(self.root, self.plan)
            self.present = True
            with self.assertRaises(_BUILD.BuildError):
                _BUILD.cleanup_worker(self.root, self.plan)

    def test_finish_never_deletes_unjoined_or_replaced_capture(self):
        with self.assertRaises(OSError):
            _BUILD.finish_operation(self.root, self.plan)
        self.assertTrue(self.capture.exists())
        with patch.object(_BUILD, "NativeBuild", self.factory):
            _BUILD.launch_operation(self.root, self.plan)
        self.capture.rename(self.capture.with_name("original-capture"))
        self.capture.mkdir(mode=0o700)
        with self.assertRaises(_BUILD.BuildError):
            _BUILD.finish_operation(self.root, self.plan)
        self.assertTrue(self.capture.exists())
        self.assertTrue(self.root.exists())

    def test_operation_disposal_failure_reports_capture_already_removed(self):
        with patch.object(_BUILD, "NativeBuild", self.factory):
            _BUILD.launch_operation(self.root, self.plan)
        remove = _BUILD.shutil.rmtree

        def fail_only_operation(path):
            if path == self.root:
                raise OSError(_PRIVATE)
            remove(path)

        with patch.object(_BUILD.shutil, "rmtree", side_effect=fail_only_operation), self.assertRaises(_BUILD.BuildError) as caught:
            _BUILD.finish_operation(self.root, self.plan)
        self.assertIn("captured inputs were removed", str(caught.exception))
        self.assertIn("No rebuild is required", str(caught.exception))
        self.assertNotIn(_PRIVATE, str(caught.exception))
        self.assertFalse(self.capture.exists())
        self.assertTrue(self.root.exists())

    def test_prepare_failure_removes_only_partial_operation(self):
        (self.checkout / "state/image-build.toml").write_bytes(_POLICY)
        partial_token = "b" * 32
        with patch.object(_BUILD.os, "getuid", return_value=1000), patch.object(_BUILD.os, "getgid", return_value=1000), \
                patch.object(_BUILD.pwd, "getpwuid", return_value=Mock(pw_dir=self.temporary.name)), \
                patch.object(_BUILD, "read_host_policy", return_value="rootlesskit"), patch.object(_BUILD, "require_private_fd"), \
                patch.object(_BUILD.socket, "if_nametoindex", return_value=2), patch.object(_BUILD.secrets, "token_hex", return_value=partial_token), \
                patch.object(_BUILD, "populate_operation", side_effect=_BUILD.BuildError("fixture: preparation failed")), \
                self.assertRaises(_BUILD.BuildError):
            _BUILD.prepare_operation(self.checkout, self.capture, "fixture0", "10m", [str(self.capture)])
        self.assertFalse((self.root.parent / ("operation." + partial_token)).exists())
        self.assertTrue(self.capture.exists())

    def test_manager_scalar_evidence_rejects_boolean_wrong_signature_and_duplicate(self):
        build = Mock()
        for raw in (b'{"type":"u","data":true}', b'{"type":"s","data":0}',
                    b'{"type":"u","data":0,"data":123}'):
            build.command.return_value = raw
            with self.subTest(raw=raw), self.assertRaises((_BUILD.BuildError, ValueError)):
                _BUILD.manager_property(build, "/unit", "service", "MainPID")

    def test_stop_command_escapes_specifiers_without_variable_expansion(self):
        command = _BUILD.systemd_command(["/path with spaces/python", "-I", "$SECRET", "%n", "a\\b"])
        self.assertTrue(command.startswith(":"))
        self.assertIn('"$SECRET"', command)
        self.assertIn('"%%n"', command)

    def test_export_metadata_is_bounded_and_has_one_immutable_identity(self):
        build = _BUILD.NativeBuild(self.root, self.plan, "export-test")
        for raw in (b"x" * (1024 * 1024 + 1), b"[]", b'{"containerimage.config.digest":"mutable"}'):
            (self.root / "export.json").write_bytes(raw)
            with patch.object(build, "docker", return_value=b""), patch.object(build, "require_worker"), \
                    self.subTest(size=len(raw)), self.assertRaises(_BUILD.BuildError):
                build.build(_CID)
            self.assertFalse((self.root / "result.json").exists())

    def test_native_container_admission_accepts_cli_projection_not_extra_grants(self):
        build = _BUILD.NativeBuild(self.root, self.plan, "admission-test")
        host = {"Privileged": False, "ReadonlyRootfs": True, "NetworkMode": "host", "Memory": 8 * 1024 ** 3,
            "MemorySwap": 8 * 1024 ** 3, "NanoCpus": 2000000000, "PidsLimit": 512, "Runtime": "runc", "CgroupnsMode": "private",
            "PublishAllPorts": False, "SecurityOpt": ["seccomp=unconfined", "apparmor=rootlesskit"], "MaskedPaths": [], "ReadonlyPaths": [],
            "Tmpfs": {"/home/user/.local/tmp": "rw,exec,size=64m,uid=1000,gid=1000", "/run/user/1000": "rw,exec,size=16m,uid=1000,gid=1000", "/tmp": "rw,noexec,size=16m"}}
        record = {"Id": _CID, "Name": "/" + build.name, "Image": _IMAGE, "AppArmorProfile": "rootlesskit",
            "Config": {"User": "1000:1000", "Labels": {**build.labels(), "io.magnet.image-build.operation": _TOKEN, "image-inherited": "allowed"}},
            "HostConfig": host, "Mounts": [{"Type": "volume", "Name": build.volume, "Destination": "/home/user/.local/share/buildkit"}]}
        with patch.object(build, "docker", return_value=json.dumps([record]).encode()):
            self.assertEqual(build.admit_container(_CID, _IMAGE), _CID)
        for field, value in (("MaskedPaths", None), ("ReadonlyPaths", ["/proc"]), ("Privileged", True), ("Memory", True),
                             ("DeviceRequests", [{}]), ("Binds", ["/var/run/docker.sock:/socket"]), ("CapAdd", ["SYS_ADMIN"]),
                             ("PortBindings", {"123/tcp": [{}]}), ("SecurityOpt", [[]]), ("Runtime", "nvidia")):
            invalid = copy.deepcopy(record)
            invalid["HostConfig"][field] = value
            with self.subTest(field=field), patch.object(build, "docker", return_value=json.dumps([invalid]).encode()), self.assertRaises(_BUILD.BuildError):
                build.admit_container(_CID, _IMAGE)
        for field, value in (("Config", []), ("HostConfig", None), ("Mounts", [None])):
            invalid = {**record, field: value}
            with self.subTest(field=field), patch.object(build, "docker", return_value=json.dumps([invalid]).encode()), self.assertRaises(_BUILD.BuildError):
                build.admit_container(_CID, _IMAGE)
        arguments = build.create_arguments(_IMAGE)
        self.assertIn("systempaths=unconfined", arguments)
        self.assertIn("--oci-worker-no-process-sandbox=false", arguments)
        for forbidden in ("--privileged", "--gpus", "--pid=host"):
            self.assertNotIn(forbidden, arguments)
