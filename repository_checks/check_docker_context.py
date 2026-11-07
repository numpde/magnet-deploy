from __future__ import annotations

import json
import os
import pty
import re
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


REVIEWED_ROOT = Path("/reviewed-root")
REPOSITORY = (
    REVIEWED_ROOT
    if (REVIEWED_ROOT / "Makefile").is_file()
    else Path(__file__).resolve().parents[1]
)
IMAGE_ID = "sha256:" + "a" * 64


class DockerContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="magnet-docker-context-")
        self.root = Path(self.temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "docker.jsonl"
        self.default = self._socket_endpoint("default")
        self.alpha = self._socket_endpoint("alpha")
        self.beta = self._socket_endpoint("beta")
        self.remote = "tcp://docker.example.invalid:2376"
        docker = self.bin / "docker"
        docker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['FAKE_DOCKER_LOG'], 'a', encoding='utf-8') as stream:\n"
            "    stream.write(json.dumps({'args': args, 'host': os.environ.get('DOCKER_HOST'),\n"
            "        'context': os.environ.get('DOCKER_CONTEXT'), 'tls': os.environ.get('DOCKER_TLS_VERIFY'),\n"
            "        'cert': os.environ.get('DOCKER_CERT_PATH')}) + '\\n')\n"
            "command = args[2:] if args[:1] == ['--host'] else args\n"
            "if command[:3] == ['context', 'ls', '--format']:\n"
            "    for name, endpoint in json.loads(os.environ['FAKE_DOCKER_CONTEXTS']).items():\n"
            "        print(name + '\\t' + endpoint)\n"
            "elif command[:2] == ['image', 'inspect']:\n"
            "    print('" + IMAGE_ID + "')\n"
            "elif command[:1] == ['compose']:\n"
            "    raise SystemExit(int(os.environ.get('FAKE_BUILD_STATUS', '0')) if 'build' in command else 0)\n"
            "elif command[:2] == ['volume', 'create']:\n"
            "    print('fake-volume')\n"
            "elif command[:1] == ['create']:\n"
            "    receipt = command[command.index('--cidfile') + 1]\n"
            "    identifier = '1' * 64 if 'runner.cid' in receipt else '2' * 64\n"
            "    with open(receipt, 'w', encoding='ascii') as stream: stream.write(identifier + '\\n')\n"
            "    print(identifier)\n"
            "elif command[:2] == ['inspect', '--format']:\n"
            "    print('true 0')\n"
            "elif command[:1] == ['wait']:\n"
            "    print('0')\n"
            "elif command[:1] in (['start'], ['stop'], ['logs'], ['rm']) or command[:2] == ['volume', 'rm']:\n"
            "    pass\n"
            "else:\n"
            "    print('unexpected fake Docker command: ' + repr(args), file=sys.stderr)\n"
            "    raise SystemExit(91)\n"
        )
        docker.chmod(0o755)
        python = self.bin / "python3"
        python.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, os, sys\n"
            "if sys.argv[-1].endswith('/scripts/retire-images.py'):\n"
            "    fd = os.open(os.getcwd(), os.O_RDONLY | os.O_DIRECTORY)\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    with open(os.environ['FAKE_RETIRE_LOG'], 'a') as log: log.write('retire\\n')\n"
            "    sys.exit(int(os.environ.get('FAKE_RETIRE_STATUS', '0')))\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n"
        )
        python.chmod(0o755)
        bash = self.bin / "bash"
        bash.write_text(
            "#!/bin/bash\n"
            "if [[ ${1:-} == scripts/test-base-build.sh ]]; then\n"
            "    exec 9<.\n"
            "    flock --shared 9\n"
            "    printf 'build\\n' >> \"$FAKE_BASE_LOG\"\n"
            "    exit \"${FAKE_BASE_STATUS:-0}\"\n"
            "fi\n"
            "exec /bin/bash \"$@\"\n"
        )
        bash.chmod(0o755)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _socket_endpoint(self, name: str) -> str:
        path = self.root / f"{name}.sock"
        return f"unix://{path}"

    def _environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            PATH=f"{self.bin}{os.pathsep}{environment['PATH']}",
            FAKE_DOCKER_LOG=str(self.log),
            FAKE_RETIRE_LOG=str(self.root / "retire.log"),
            FAKE_BASE_LOG=str(self.root / "base.log"),
            FAKE_DOCKER_CONTEXTS=json.dumps(
                {
                    "default": self.default,
                    "alpha": self.alpha,
                    "beta": self.beta,
                    "remote": self.remote,
                }
            ),
            DOCKER_CONTEXT="ambient-context-must-not-select",
            DOCKER_HOST="unix:///ambient/docker.sock",
            DOCKER_TLS_VERIFY="1",
            DOCKER_CERT_PATH="/ambient/certificates",
        )
        environment.pop("MAGNET_DOCKER_ENDPOINT", None)
        # Nested fake-context checks must not inherit the outer Make invocation's
        # command-line context through MAKEFLAGS or MAKEOVERRIDES.
        environment.pop("MAKEFLAGS", None)
        environment.pop("MAKEOVERRIDES", None)
        environment.pop("MFLAGS", None)
        return environment

    def _records(self) -> list[dict[str, object]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def _compose_invocations(self, action: str) -> list[list[str]]:
        """Select an actual Compose subcommand, not its shared service name."""
        prefix = ["compose", "-p", "magnet-deploy-test", "-f", "compose/test.yml", action]
        return [
            args[8:]
            for record in self._records()
            if (args := record["args"])[2:8] == prefix
        ]

    def _assert_single_test_run(self, directory: str, *, file: str | None = None) -> None:
        """A suite builds one image and runs one exact installed test command."""
        self.assertEqual(self._compose_invocations("build"), [["python-unit-test-runner"]])
        command = [
            "--pull", "never", "--rm", "--no-deps", "--no-TTY",
            "python-unit-test-runner", f"/test-suites/{directory}",
        ]
        if file is not None:
            command.extend(("--pattern", file))
        self.assertEqual(self._compose_invocations("run"), [command])

    # Nested Make is deliberately unattended. stdin=DEVNULL does not prevent
    # select-docker-endpoint.py from opening the operator's /dev/tty; a new
    # session removes that controlling terminal without changing production
    # context selection or the explicit PTY test below.
    def _make(
        self,
        *arguments: str,
        environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "--no-print-directory", *arguments],
            cwd=REPOSITORY,
            env=environment or self._environment(),
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            capture_output=True,
            text=True,
            check=False,
        )

    def _make_dry_run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "--no-print-directory", "--trace", "-n", *arguments],
            cwd=REPOSITORY,
            env=self._environment(),
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_installed_suite_reuses_one_exact_module_selector(self) -> None:
        for goal, file, directory in (
            ("test/unit", "test_process_operation_task_exit.py", "unit"),
            ("test/integration", "test_interpreter_lane_isolation.py", "integration"),
            ("check/container-posture", "test_wheel_download.py", "repository"),
        ):
            with self.subTest(goal=goal):
                self.log.unlink(missing_ok=True)
                result = self._make(goal, "DOCKER_CONTEXT=alpha", f"TEST={file}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self._assert_single_test_run(directory, file=file)
                self.assertEqual(
                    {record["host"] for record in self._records()
                     if record["args"][:2] != ["context", "ls"]},
                    {self.alpha},
                )

    def test_unspecified_test_runs_the_complete_existing_suite(self) -> None:
        for goal, directory in (
            ("test/unit", "unit"),
            ("test/integration", "integration"),
            ("test/contract", "contract"),
            ("check/container-posture", "repository"),
        ):
            with self.subTest(goal=goal):
                self.log.unlink(missing_ok=True)
                result = self._make(goal, "DOCKER_CONTEXT=alpha")
                self.assertEqual(result.returncode, 0, result.stderr)
                self._assert_single_test_run(directory)

    def test_test_selector_refuses_invalid_and_foreign_modules_before_image_build(self) -> None:
        for value in (
            "",
            "../test_process_operation_task_exit.py",
            "tests/unit/test_process_operation_task_exit.py",
            "test_*.py",
            "test_not_in_unit.py",
            "TEST_UNIT.py",
        ):
            with self.subTest(test=value):
                self.log.unlink(missing_ok=True)
                result = self._make("test/unit", "DOCKER_CONTEXT=alpha", f"TEST={value}")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Cannot select a test", result.stderr)
                self.assertFalse(any("compose" in record["args"] for record in self._records()),
                                 "Bad selection initiated an image build or test runner")

    def test_test_selector_rejects_aggregate_and_untrusted_environment(self) -> None:
        aggregate = self._make("test", "DOCKER_CONTEXT=alpha",
                               "TEST=test_process_operation_task_exit.py")
        self.assertNotEqual(aggregate.returncode, 0)
        self.assertIn("Cannot select a test", aggregate.stderr)
        self.assertFalse(any("compose" in record["args"] for record in self._records()))

        environment = self._environment()
        environment["TEST"] = "test_process_operation_task_exit.py"
        self.log.unlink(missing_ok=True)
        result = self._make("test/unit", "DOCKER_CONTEXT=alpha", environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("command line", result.stderr)
        self.assertFalse(any("compose" in record["args"] for record in self._records()))

    def test_parallel_make_rejects_invalid_test_before_image_work(self) -> None:
        result = self._make(
            "-j2", "test/unit", "DOCKER_CONTEXT=alpha", "TEST=test_not_in_unit.py",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot select a test", result.stderr)
        self.assertFalse(any("compose" in record["args"] for record in self._records()),
                         "Parallel Make launched Docker despite invalid test selection")

    def test_removed_dual_selector_is_rejected_without_running_suite(self) -> None:
        for argument in ("TEST_SUITE=unit",
                         "TEST_FILE=test_process_operation_task_exit.py"):
            with self.subTest(argument=argument):
                self.log.unlink(missing_ok=True)
                result = self._make("test/unit", "DOCKER_CONTEXT=alpha", argument)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("TEST_SUITE and TEST_FILE were retired", result.stderr)
                self.assertFalse(any("compose" in record["args"] for record in self._records()))

    def test_test_selector_is_data_not_make_or_shell_syntax(self) -> None:
        marker = self.root / "test-selector-executed"
        value = f"$(shell touch {marker})"
        result = self._make("test/unit", "DOCKER_CONTEXT=alpha", f"TEST={value}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Cannot select a test", result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(any("compose" in record["args"] for record in self._records()))

    def test_explicit_context_pins_make_and_nested_cleanup_commands(self) -> None:
        environment = self._environment()
        # `$(shell ...)` can see variables from Make's original environment
        # even when recipes do not export them. Only the command-line selector
        # may choose the endpoint for this top-level invocation.
        environment.update(
            DOCKER_CONTEXT_INPUT="beta",
            DOCKER_CONTEXT_INPUT_ORIGIN="command line",
            MAGNET_DOCKER_ENDPOINT=self.beta,
            MAKELEVEL="1",
        )
        result = self._make(
            "check/test-image",
            "test/generation-oom",
            "DOCKER_CONTEXT=alpha",
            environment=environment,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        records = self._records()
        context_lists = [
            record for record in records if record["args"][:3] == ["context", "ls", "--format"]
        ]
        self.assertEqual(len(context_lists), 1)
        operations = [record for record in records if record["args"][:2] != ["context", "ls"]]
        self.assertGreater(len(operations), 10)
        for record in operations:
            self.assertEqual(record["host"], self.alpha)
            self.assertIsNone(record["context"])
            self.assertIsNone(record["tls"])
            self.assertIsNone(record["cert"])
            args = record["args"]
            self.assertEqual(args[:2], ["--host", self.alpha])

    def test_missing_context_fails_before_any_daemon_operation(self) -> None:
        result = self._make("check/test-image")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DOCKER_CONTEXT=<name>", result.stderr)
        self.assertIn("local Unix-socket contexts: default, alpha, beta", result.stderr)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["context", "ls"])
        for key in ("host", "context", "tls", "cert"):
            self.assertIsNone(records[0][key])

    def test_remote_context_is_rejected_before_daemon_operation(self) -> None:
        result = self._make("check/test-image", "DOCKER_CONTEXT=remote")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not a local Unix socket", result.stderr)
        self.assertEqual(len(self._records()), 1)

    def test_context_name_is_data_not_shell_or_make_syntax(self) -> None:
        marker = self.root / "context-input-was-executed"
        malicious = f"$(shell touch {marker})"
        result = self._make("check/test-image", f"DOCKER_CONTEXT={malicious}")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker does not list that context", result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(len(self._records()), 1)

    def test_explicit_default_uses_its_inspected_endpoint(self) -> None:
        result = self._make("check/test-image", "DOCKER_CONTEXT=default")
        self.assertEqual(result.returncode, 0, result.stderr)
        operations = [record for record in self._records() if record["args"][:2] != ["context", "ls"]]
        self.assertTrue(operations)
        for record in operations:
            self.assertEqual(record["host"], self.default)
            self.assertEqual(record["args"][:2], ["--host", self.default])

    def test_provider_update_admits_wheelhouse_and_selects_context_once(self) -> None:
        result = self._make_dry_run(
            "provider/deployment/update",
            "DEPLOYMENT=demo",
            "WHEELHOUSE=/cache/shared wheelhouse",
            "DOCKER_CONTEXT=alpha",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("scripts/provider-deployment-update.sh", result.stdout)
        context_lists = [
            record for record in self._records()
            if record["args"][:3] == ["context", "ls", "--format"]
        ]
        operations = [
            record for record in self._records()
            if record["args"][:2] != ["context", "ls"]
        ]
        self.assertEqual(len(context_lists), 1)
        self.assertEqual(operations, [])

    def test_plain_provider_up_remains_non_building(self) -> None:
        result = self._make_dry_run(
            "provider/deployment/up", "DEPLOYMENT=demo", "DOCKER_CONTEXT=alpha"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('scripts/provider-deployment.sh "up"', result.stdout)
        self.assertNotIn("provider/image/build", result.stdout)
        self.assertNotIn("provider-deployment-update.sh", result.stdout)
        context_lists = [
            record for record in self._records()
            if record["args"][:3] == ["context", "ls", "--format"]
        ]
        self.assertEqual(len(context_lists), 1)

    def test_poisoned_selector_environment_cannot_replace_missing_make_input(self) -> None:
        environment = self._environment()
        environment.pop("DOCKER_CONTEXT")
        environment.update(
            DOCKER_CONTEXT_INPUT="alpha",
            DOCKER_CONTEXT_INPUT_ORIGIN="command line",
            MAGNET_DOCKER_ENDPOINT=self.alpha,
            MAKELEVEL="1",
        )
        result = self._make("check/test-image", environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DOCKER_CONTEXT=<name>", result.stderr)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["args"][:2], ["context", "ls"])
        for key in ("host", "context", "tls", "cert"):
            self.assertIsNone(records[0][key])

    def test_command_line_host_override_is_rejected(self) -> None:
        result = self._make("check/test-image", "DOCKER_CONTEXT=alpha", "DOCKER_HOST=unix:///other.sock")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DOCKER_HOST", result.stderr)
        self.assertEqual(self._records(), [])

    def test_test_image_retirement_follows_success_and_releases_the_lock(self) -> None:
        environment = self._environment()
        retire_log = Path(environment["FAKE_RETIRE_LOG"])
        result = self._make("check/test-image", "DOCKER_CONTEXT=alpha", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(retire_log.read_text(), "retire\n")

        retire_log.unlink()
        environment["FAKE_BUILD_STATUS"] = "7"
        result = self._make("check/test-image", "DOCKER_CONTEXT=alpha", environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(retire_log.exists())

        del environment["FAKE_BUILD_STATUS"]
        environment["FAKE_RETIRE_STATUS"] = "7"
        result = self._make("check/test-image", "DOCKER_CONTEXT=alpha", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(retire_log.read_text(), "retire\n")
        self.assertIn("retirement did not complete", result.stderr)

    def test_test_base_retirement_follows_success_and_releases_the_lock(self) -> None:
        environment = self._environment()
        retire_log = Path(environment["FAKE_RETIRE_LOG"])
        arguments = ("test-image/base/build", "DOCKER_CONTEXT=alpha", "WHEELHOUSE=/fixture")
        result = self._make(*arguments, environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(retire_log.read_text(), "retire\n")

        retire_log.unlink()
        environment["FAKE_BASE_STATUS"] = "7"
        result = self._make(*arguments, environment=environment)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(retire_log.exists())

        del environment["FAKE_BASE_STATUS"]
        environment["FAKE_RETIRE_STATUS"] = "7"
        result = self._make(*arguments, environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(retire_log.read_text(), "retire\n")
        self.assertIn("retirement did not complete", result.stderr)

    def test_unclassified_target_cannot_use_docker_command_without_selection(self) -> None:
        makefile = self.root / "unclassified.mk"
        makefile.write_text(
            f"include {REPOSITORY / 'Makefile'}\n"
            ".PHONY: unclassified-docker\n"
            "unclassified-docker:\n"
            "\t$(DOCKER_COMMAND) info\n",
            encoding="utf-8",
        )
        environment = self._environment()
        environment["MAGNET_DOCKER_ENDPOINT"] = self.alpha
        result = self._make(
            "-f", str(makefile), "unclassified-docker", environment=environment,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not select a Docker context", result.stderr)
        self.assertEqual(self._records(), [])

    def test_non_docker_goals_do_not_resolve_or_prompt_for_context(self) -> None:
        for goal in ("help", "runner/list", "provider/deployment/list"):
            with self.subTest(goal=goal):
                result = self._make(goal)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._records(), [])

    def test_interactive_menu_selects_one_of_local_sockets(self) -> None:
        environment = self._environment()
        pid, terminal = pty.fork()
        if pid == 0:
            os.execvpe(
                "make",
                ["make", "--no-print-directory", "check/test-image"],
                environment,
            )
        os.write(terminal, b"3\n")
        output = bytearray()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            ready, _, _ = select.select([terminal], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(terminal, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output.extend(chunk)
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                self.assertEqual(os.waitstatus_to_exitcode(status), 0, output.decode(errors="replace"))
                break
        else:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
            self.fail("Docker context menu did not return after selecting a local context")
        text = output.decode(errors="replace")
        self.assertIn("1) default", text)
        self.assertIn("2) alpha", text)
        self.assertIn("3) beta", text)
        self.assertNotIn("remote", text)
        self.assertEqual(
            sum(record["args"][:3] == ["context", "ls", "--format"] for record in self._records()),
            1,
        )
        operations = [
            record for record in self._records() if record["args"][:2] != ["context", "ls"]
        ]
        self.assertTrue(operations)
        self.assertTrue(all(record["host"] == self.beta for record in operations))

    def test_runtime_sources_do_not_force_a_default_context_or_socket(self) -> None:
        sources = [REPOSITORY / "Makefile", *sorted((REPOSITORY / "scripts").glob("*.sh"))]
        forbidden_patterns = (
            r"--context\s+[^\s'\"]+",
            r"(?m)^\s*(?:override\s+)?DOCKER_CONTEXT\s*[:?+]?=",
            # A literal socket value pins the runtime to one host path. A
            # shell glob after the scheme only validates that an endpoint is
            # local, so it must not count as a pinned default.
            r"unix:///(?!\*)",
        )
        self.assertIsNotNone(re.search(forbidden_patterns[-1], "unix:///var/run/docker.sock"))
        self.assertIsNone(re.search(forbidden_patterns[-1], '[[ "$DOCKER_HOST" == unix:///* ]]'))
        for source in sources:
            text = source.read_text(encoding="utf-8")
            if source.name == "Makefile":
                # This test command includes an explicit synthetic socket for
                # unrelated selector checks; it is not runtime configuration.
                text = text.split(
                    "# Exercise GNU Make itself: command-line variables are recursive Make syntax,",
                    maxsplit=1,
                )[0]
            with self.subTest(source=source.name):
                for pattern in forbidden_patterns:
                    self.assertIsNone(re.search(pattern, text))


if __name__ == "__main__":
    unittest.main()
