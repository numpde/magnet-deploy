"""The real build caller retains the shared checkout lease through publication."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from make import build as builder
from make.runtime import Runtime
from make.bootstrap.acquisition.tools.work import checkout_image_lease, write_record


class BuildLeaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

        self.enterContext(patch.object(builder, "ROOT", self.root))
        self.runtime = Runtime("unix:///fixture-engine.sock", "")

        self.runtime.run = Mock(side_effect=self.git)
        self.revision = "a" * 40

    def git(self, command, **kwargs):
        with self.assertRaises(RuntimeError) as busy:
            with checkout_image_lease(self.root, exclusive=True):
                self.fail("Git admission ran without the exclusive build lease")

        self.assertIsInstance(busy.exception.__cause__, BlockingIOError)

        if command[:2] == ["git", "status"]:
            return SimpleNamespace(stdout="")

        self.assertEqual(["git", "rev-parse", "HEAD"], command)

        return SimpleNamespace(stdout=self.revision + "\n")

    def test_actual_runtime_build_holds_lease_before_admission_through_publication(self):
        def build_captured(runtime, profile, pool, revision, run):
            self.assertIs(self.runtime, runtime)
            self.assertEqual("provider-default", profile)
            self.assertEqual(self.revision, revision)

            with self.assertRaises(RuntimeError) as busy:
                with checkout_image_lease(self.root, exclusive=True):
                    self.fail("A competing owner entered during build publication")

            self.assertIsInstance(busy.exception.__cause__, BlockingIOError)
            write_record(run / "images.json", {"images": [{"id": "sha256:" + "b" * 64}]})

        with patch.object(builder, "build_captured", side_effect=build_captured) as effect:
            builder.build(self.runtime, "provider-default", Path("/fixture-pool"))

        effect.assert_called_once()
        self.assertEqual(2, self.runtime.run.call_count)
        self.assertEqual(1, len(list((self.root / "tmp").glob("*_build"))))

        with checkout_image_lease(self.root, exclusive=True):
            pass

    def test_busy_checkout_refuses_before_git_allocation_or_builder_effect(self):
        with patch.object(builder, "build_captured") as effect:
            with checkout_image_lease(self.root, exclusive=True):
                with self.assertRaises(RuntimeError) as busy:
                    builder.build(self.runtime, "provider-default", Path("/fixture-pool"))

        self.assertIsInstance(busy.exception.__cause__, BlockingIOError)
        self.runtime.run.assert_not_called()
        effect.assert_not_called()
        self.assertFalse((self.root / "tmp").exists())

    def test_builder_failure_releases_lease_without_settling_unknown_engine_work(self):
        failure = OSError("fixture builder client failed")

        with patch.object(builder, "build_captured", side_effect=failure):
            with self.assertRaises(OSError) as raised:
                builder.build(self.runtime, "provider-default", Path("/fixture-pool"))

        self.assertIs(failure, raised.exception)
        self.assertEqual(1, len(list((self.root / "tmp").glob("*_build.in-progress"))))

        with checkout_image_lease(self.root, exclusive=True):
            pass
