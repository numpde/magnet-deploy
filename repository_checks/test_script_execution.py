"""Isolated regression cases for host script invocation and image entrypoints."""

from pathlib import Path
import runpy
import tempfile
import unittest

_CHECKER = runpy.run_path(str(Path(__file__).with_name("check_script_execution.py")))
make_launcher_errors = _CHECKER["make_launcher_errors"]
runner_entrypoint_errors = _CHECKER["_runner_entrypoint_errors"]
script_errors = _CHECKER["_script_errors"]


class MakeLaunchTests(unittest.TestCase):
    def test_nonexecutable_direct_command_is_rejected(self):
        for source in (
            "check/fixture:\n\t@repository_checks/check-fixture.sh\n",
            "check/fixture:\n\t@./repository_checks/check-fixture.sh\n",
            "check/fixture:\n\t@$(GUARD); repository_checks/check-fixture.sh\n",
            "VALUE := $(shell scripts/test-base-image.sh)\n",
        ):
            with self.subTest(source=source):
                path = ("scripts/test-base-image.sh" if "test-base-image" in source
                        else "repository_checks/check-fixture.sh")
                errors = make_launcher_errors(source, {path: "100644"})
                self.assertEqual(len(errors), 1)
                self.assertIn("use an interpreter or commit its executable bit", errors[0])

    def test_interpreted_shell_and_python_scripts_do_not_need_execute_bit(self):
        source = "\n".join((
            "check/fixture:",
            "\t@bash repository_checks/check-fixture.sh",
            "\t@$(GUARD); source scripts/helper.sh; echo verified",
            "\t@. scripts/operator-input.sh; echo verified",
            "\t@python3 -B -P scripts/verify.py",
            "PYTHON := $(shell python3 -B -P scripts/select.py)",
        ))
        modes = {path: "100644" for path in (
            "repository_checks/check-fixture.sh", "scripts/helper.sh",
            "scripts/operator-input.sh", "scripts/verify.py", "scripts/select.py",
        )}
        self.assertEqual(make_launcher_errors(source, modes), [])

    def test_wrong_interpreter_is_rejected_even_with_execute_bit(self):
        source = "check/fixture:\n\t@python3 repository_checks/check-fixture.sh\n"
        errors = make_launcher_errors(source, {"repository_checks/check-fixture.sh": "100755"})
        self.assertEqual(len(errors), 1)
        self.assertIn("cannot interpret", errors[0])

    def test_executable_direct_launch_is_accepted(self):
        source = "check/fixture:\n\t@$(GUARD); scripts/tool.sh\n"
        self.assertEqual(make_launcher_errors(source, {"scripts/tool.sh": "100755"}), [])

    def test_untracked_script_is_rejected(self):
        source = "check/fixture:\n\t@repository_checks/unknown.sh\n"
        self.assertIn("not tracked", make_launcher_errors(source, {})[0])


class TrackedShellTests(unittest.TestCase):
    def test_checkout_mode_is_checked_against_the_git_index(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "script.sh"
            script.write_text("#!/usr/bin/env bash\nexit 0\n")
            script.chmod(0o644)
            errors = script_errors(root, {"script.sh": "100755"})
            self.assertEqual(len(errors), 1)
            self.assertIn("differs from Git mode", errors[0])
            script.chmod(0o755)
            self.assertEqual(script_errors(root, {"script.sh": "100755"}), [])

    def test_syntax_and_shebang_are_checked_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "script.sh"
            script.write_text("#!/usr/bin/env bash\nfi\n")
            script.chmod(0o644)
            errors = script_errors(root, {"script.sh": "100644"})
            self.assertEqual(len(errors), 1)
            self.assertIn("syntax check failed", errors[0])
            script.write_text("echo no-shebang\n")
            self.assertIn("unsupported shell shebang", script_errors(root, {"script.sh": "100644"})[0])


class RunnerEntrypointTests(unittest.TestCase):
    def test_blanked_executable_grant_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            parent = root / "models/fixture/runner"
            parent.mkdir(parents=True)
            dockerfile = parent / "Dockerfile.runner"
            dockerfile.write_text(
                'COPY models/fixture/runner/serve.sh runner/\n'
                'RUN chmod 0444 runner/runner-entrypoint.sh runner/serve.sh\n'
                'ENTRYPOINT ["/opt/fixture/runner/runner-entrypoint.sh"]\n'
                'CMD ["/opt/fixture/runner/serve.sh"]\n'
            )
            modes = {
                "models/fixture/runner/runner-entrypoint.sh": "100755",
                "models/fixture/runner/serve.sh": "100755",
            }
            errors = runner_entrypoint_errors(root, modes)
            self.assertEqual(len(errors), 2)
            self.assertTrue(all("not made executable" in error for error in errors))
            dockerfile.write_text(
                dockerfile.read_text() +
                'RUN chmod 0555 runner/runner-entrypoint.sh runner/serve.sh\n'
            )
            self.assertEqual(runner_entrypoint_errors(root, modes), [])
            modes["models/fixture/runner/serve.sh"] = "100644"
            self.assertIn("Git mode 100755", repr(runner_entrypoint_errors(root, modes)))


if __name__ == "__main__":
    unittest.main()
