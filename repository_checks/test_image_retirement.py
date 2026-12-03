"""Retire only obsolete owned images and honor real image-operation locks."""

import copy
import fcntl
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from make.bootstrap.acquisition.tools.work import allocate_run, complete_run


_ROOT = Path("/reviewed-root")
_RETIRE = runpy.run_path(str(_ROOT / "scripts/retire-images.py"))
_SELECT = _RETIRE["select_images"]
_REFUSED = _RETIRE["RetirementRefused"]
_LOCK = _ROOT / "scripts/image-operation-lock.sh"
_OLD_INPUT = "sha256:" + "a" * 64
_CURRENT_INPUT = "sha256:" + "b" * 64
_TEST_BASE = "magnet-deploy/python-test-base:" + "e" * 64
_PRIVATE = "private-recipe-content-must-not-be-rendered"


def _image(number, *, role="provider", input_id=_OLD_INPUT, tags=None):
    labels = {"io.magnet.image.input-id": input_id}
    suffix = input_id.removeprefix("sha256:")
    if role == "provider":
        labels["io.magnet.provider.contract-inventory.v2"] = (
            '{"implementations":[{"implementation_ref":"e01",'
            '"runner_contract_id":"magnet.e01.runner.v4",'
            '"runner_ref":"e_01_jvae_nmrexp"},{"implementation_ref":"e02",'
            '"runner_contract_id":"magnet.e02.runner.v3",'
            '"runner_ref":"e_02_ch_nmrexp"}],"product_id":"default"}'
        )
        canonical = "magnet-deploy/provider:inputs-" + suffix
    elif role == "runner":
        labels.update({
            "io.magnet.runner.ref": "e_01_jvae_nmrexp",
            "io.magnet.runner.contract-id": "magnet.e01.runner.v4",
            "io.magnet.runner.target": "cpu-x86_64",
        })
        canonical = "magnet-deploy/runner/e_01_jvae_nmrexp/cpu-x86_64:inputs-" + suffix
    else:
        labels = {"io.magnet.image.role": role}
        canonical = "magnet-deploy/python-unit-test:local" if role == "test" else _TEST_BASE
    return {
        "Id": "sha256:" + f"{number:064x}",
        "Created": "2020-01-01T00:00:00Z",
        "RepoTags": [canonical] if tags is None else tags,
        "RepoDigests": [],
        "Config": {"Labels": labels},
    }


class ImageRetirementSelectionTests(unittest.TestCase):
    def choose(self, *images, protected=()):
        return _SELECT(list(images), set(protected), {_CURRENT_INPUT}, _TEST_BASE)

    def test_recent_and_future_images_are_retained(self):
        recent, future = _image(1), _image(2, role="test", tags=[])
        recent["Created"] = (datetime.now(timezone.utc) - timedelta(hours=23)).isoformat()
        future["Created"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.assertEqual(self.choose(recent, future), [])

    def test_only_old_unaliased_installer_images_are_eligible(self):
        old = _image(1, role="installer", tags=[])
        tagged = _image(2, role="installer", tags=["operator/retained:installer"])
        protected = _image(3, role="installer", tags=[])
        self.assertEqual(self.choose(old, tagged, protected, protected={protected["Id"]}), [old["Id"]])

    def test_recent_image_with_invalid_identity_blocks_retirement(self):
        recent = _image(2)
        recent["Created"] = datetime.now(timezone.utc).isoformat()
        recent["Config"]["Labels"]["io.magnet.image.input-id"] = _PRIVATE
        with self.assertRaises(_REFUSED):
            self.choose(_image(1), recent)

    def test_old_canonical_runtime_images_are_eligible_but_current_inputs_are_retained(self):
        old_provider = _image(1)
        old_runner = _image(2, role="runner")
        current = _image(3, input_id=_CURRENT_INPUT)
        self.assertEqual(
            set(self.choose(old_provider, current, old_runner)),
            {old_provider["Id"], old_runner["Id"]},
        )

    def test_stopped_deployment_and_container_protection_outweigh_old_inputs(self):
        selected_while_down = _image(1)
        borrowed_by_container = _image(2, role="runner")
        unselected = _image(3)
        self.assertEqual(
            self.choose(
                selected_while_down, borrowed_by_container, unselected,
                protected=(selected_while_down["Id"], borrowed_by_container["Id"]),
            ),
            [unselected["Id"]],
        )

    def test_untagged_owned_runtime_can_retire_without_inventing_tag_ownership(self):
        old = _image(1, tags=[])
        current = _image(2, input_id=_CURRENT_INPUT, tags=[])
        old["RepoTags"] = None
        old["RepoDigests"] = None
        self.assertEqual(self.choose(old, current), [old["Id"]])

    def test_foreign_or_additional_tag_and_digest_aliases_keep_the_whole_image(self):
        for alteration in (
            lambda image: image.update(RepoTags=["other-owner/manual:keep"]),
            lambda image: image["RepoTags"].append("other-owner/manual:keep"),
            lambda image: image["RepoDigests"].append("registry.example/owner@sha256:" + "c" * 64),
        ):
            image = _image(1)
            alteration(image)
            with self.subTest(image=image):
                self.assertEqual(self.choose(image), [])

    def test_runtime_tag_coordinates_must_match_the_owned_labels(self):
        provider = _image(1, tags=["magnet-deploy/provider:inputs-" + "c" * 64])
        runner = _image(2, role="runner")
        runner["RepoTags"] = [runner["RepoTags"][0].replace("/cpu-x86_64:", "/cuda13-x86_64:")]
        self.assertEqual(self.choose(provider, runner), [])

    def test_local_digest_aliases_allow_obsolete_images_but_preserve_borrowers(self):
        provider = _image(1)
        runner = _image(2, role="runner")
        base = _image(3, role="test-base", tags=["magnet-deploy/python-test-base:" + "d" * 64])
        current = _image(4, input_id=_CURRENT_INPUT)
        protected = _image(5)
        for image in (provider, runner, base, current, protected):
            image["RepoDigests"] = [image["RepoTags"][0].rsplit(":", 1)[0] + "@" + image["Id"]]
        self.assertEqual(
            self.choose(provider, runner, base, current, protected, protected={protected["Id"]}),
            [provider["Id"], runner["Id"], base["Id"]],
        )

    def test_other_digest_identity_or_repository_still_preserves_image(self):
        for digest in (
            "magnet-deploy/provider@sha256:" + "c" * 64,
            "registry.example/provider@sha256:" + f"{1:064x}",
        ):
            image = _image(1)
            image["RepoDigests"] = [digest]
            with self.subTest(digest=digest):
                self.assertEqual(self.choose(image), [])

    def test_repository_name_alone_does_not_authorize_retirement(self):
        unknown = _image(1)
        unknown["Config"]["Labels"] = None
        self.assertEqual(self.choose(unknown), [])

    def test_current_test_image_and_base_are_retained_while_unselected_old_test_images_retire(self):
        current_test = _image(1, role="test")
        current_base = _image(2, role="test-base")
        old_test = _image(3, role="test", tags=[])
        old_base = _image(4, role="test-base", tags=["magnet-deploy/python-test-base:" + "d" * 64])
        foreign_test = _image(5, role="test", tags=["other-owner/test:keep"])
        self.assertEqual(
            set(self.choose(current_test, current_base, old_test, old_base, foreign_test)),
            {old_test["Id"], old_base["Id"]},
        )

    def test_explicit_container_protection_also_applies_to_old_test_images(self):
        image = _image(1, role="test", tags=[])
        self.assertEqual(self.choose(image, protected=(image["Id"],)), [])

    def test_malformed_owned_metadata_refuses_the_entire_selection_without_private_values(self):
        valid = _image(1)
        alterations = (
            lambda image: image.pop("Created"),
            lambda image: image.update(Created="2020-01-01T00:00:00"),
            lambda image: image.update(Id=_PRIVATE),
            lambda image: image.update(RepoTags=_PRIVATE),
            lambda image: image.update(RepoTags=[42]),
            lambda image: image.update(RepoDigests=_PRIVATE),
            lambda image: image.pop("RepoTags"),
            lambda image: image.pop("RepoDigests"),
            lambda image: image["Config"]["Labels"].update({"io.magnet.image.input-id": _PRIVATE}),
        )
        for alteration in alterations:
            invalid = _image(2)
            alteration(invalid)
            with self.subTest(alteration=alteration):
                with self.assertRaises(_REFUSED) as caught:
                    self.choose(valid, invalid)
                self.assertNotIn(_PRIVATE, str(caught.exception))

    def test_selection_leaves_engine_metadata_unchanged(self):
        image = _image(1)
        before = copy.deepcopy(image)
        self.assertEqual(self.choose(image), [image["Id"]])
        self.assertEqual(image, before)


class ImageOperationLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def holder(self, *, announce=False):
        command = (
            'source "$1"; '
            + ('printf "STARTING\\n"; ' if announce else '')
            + 'hold_image_operation_lock "$2"; printf "LOCKED\\n"; IFS= read -r release'
        )
        child = subprocess.Popen(
            ["bash", "-eu", "-c", command, "bash", str(_LOCK), str(self.directory)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, start_new_session=True,
        )
        self.addCleanup(self.release, child)
        return child

    def release(self, child):
        if child.poll() is None:
            try:
                child.communicate(b"release\n", timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate(timeout=5)
        else:
            child.communicate(timeout=5)

    def line(self, child):
        self.assertTrue(select.select([child.stdout], [], [], 5)[0], "Image-operation lock holder did not reach its expected boundary.")
        return child.stdout.readline()

    def test_two_shared_operations_keep_exclusive_retirement_blocked_until_both_finish(self):
        first, second = self.holder(), self.holder()
        self.assertEqual(self.line(first), b"LOCKED\n")
        self.assertEqual(self.line(second), b"LOCKED\n")
        descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.release(first)
        self.assertEqual(first.returncode, 0)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.release(second)
        self.assertEqual(second.returncode, 0)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(descriptor, fcntl.LOCK_UN)

    def test_shared_operation_waits_for_an_existing_exclusive_retirement(self):
        descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child = self.holder(announce=True)
        self.assertEqual(self.line(child), b"STARTING\n")
        self.assertEqual(select.select([child.stdout], [], [], 0.1)[0], [])
        self.assertIsNone(child.poll())
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        stdout, stderr = child.communicate(b"release\n", timeout=5)
        self.assertEqual(child.returncode, 0, stderr.decode())
        self.assertEqual(stdout, b"LOCKED\n")

    def test_retirement_cli_refuses_busy_directory_before_attempting_engine_work(self):
        descriptor = os.open(_ROOT, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        try:
            result = subprocess.run(
                [sys.executable, "-B", str(_ROOT / "scripts/retire-images.py")],
                env={**os.environ, "TEST_BASE_IMAGE": _TEST_BASE, "PATH": "/unavailable"},
                capture_output=True, timeout=5,
            )
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertIn("another build or deployment is active", result.stderr.decode().lower())


class RecordingImagePorts:
    """Supply native command replies while recording requested Engine effects."""

    def __init__(self, root, images):
        self.root = root
        self.images = {image["Id"]: copy.deepcopy(image) for image in images}
        self.calls = []
        self.removals = []
        self.containers = {}
        self.recipe_images = []
        self.fresh_borrowers = set()
        self.fresh_aliases = set()
        self.fresh_metadata = {}
        self.inspections = {}
        self.ps_failure = 0
        self.short_metadata = False
        self.first_removal_metadata = None
        self.product_inputs = {}
        self.runner_inputs = {}
        self.catalogue = ["products/default/provider-deployment.toml"]
        self.add_runner("e_01_jvae_nmrexp")

    def add_runner(self, runner):
        prefix = f"models/{runner}/runner"
        self.catalogue.extend([
            prefix + "/pyproject.toml",
            prefix + "/targets/cpu-x86_64/Dockerfile.lock",
            prefix + "/targets/cpu-x86_64/Dockerfile.lock.dockerignore",
            prefix + "/targets/cpu-x86_64/requirements.lock",
        ])

    def __call__(self, arguments, **options):
        arguments = list(arguments)
        if arguments[:3] == ["docker", "--host", "unix:///fixture.sock"]:
            arguments = ["docker", *arguments[3:]]
        self.calls.append(arguments)
        output, status = self.reply(arguments)
        options["stdout"].write(output.encode())
        options["stderr"].write(_PRIVATE.encode())
        return subprocess.CompletedProcess(arguments, status)

    def reply(self, arguments):
        if arguments == ["git", "-C", str(self.root), "rev-parse", "HEAD"]:
            return "f" * 40 + "\n", 0
        if arguments[:4] == ["git", "-C", str(self.root), "ls-tree"]:
            return "".join(path + "\n" for path in self.catalogue), 0
        if arguments == [str(self.root / "scripts/test-base-image.sh")]:
            return _TEST_BASE + "\n", 0
        if arguments[0] == str(self.root / "scripts/image-build-inputs.sh"):
            if arguments[2] == "provider":
                value = self.product_inputs.get(arguments[-1], _CURRENT_INPUT)
            else:
                value = self.runner_inputs.get(tuple(arguments[-2:]), _CURRENT_INPUT)
            return value + "\n", 0
        if arguments == [str(self.root / "scripts/list-runner-targets.sh")]:
            return "RUNNER=e_01_jvae_nmrexp TARGET=cpu-x86_64\n", 0
        if arguments[0] != "docker":
            raise AssertionError("Unexpected external command in retirement proof.")
        command = arguments[1:]
        if command[:1] == ["compose"]:
            return "".join(image + "\n" for image in self.recipe_images), 0
        if command == ["ps", "--all", "--quiet", "--no-trunc"]:
            return "".join(identifier + "\n" for identifier in self.containers), self.ps_failure
        if command[:5] == ["ps", "--all", "--quiet", "--no-trunc", "--filter"]:
            image = command[5].removeprefix("ancestor=")
            return ("c" * 64 + "\n" if image in self.fresh_borrowers else ""), 0
        if command[:5] == ["inspect", "--type", "container", "--format", "{{.Image}}"]:
            return "".join(self.containers[identifier] + "\n" for identifier in command[5:]), 0
        if command[:6] == ["image", "ls", "--all", "--quiet", "--no-trunc", "--filter"]:
            label = command[6].removeprefix("label=")
            return "".join(identifier + "\n" for identifier, image in self.images.items()
                           if label in image["Config"]["Labels"]), 0
        if command[:2] == ["image", "inspect"]:
            rows = []
            for identifier in command[2:]:
                self.inspections[identifier] = self.inspections.get(identifier, 0) + 1
                if self.inspections[identifier] > 1 and identifier in self.fresh_metadata:
                    return json.dumps(self.fresh_metadata[identifier]), 0
                image = copy.deepcopy(self.images[identifier])
                if self.inspections[identifier] > 1 and identifier in self.fresh_aliases:
                    image["RepoTags"] = ["other-owner/manual:keep"]
                rows.append(image)
            if self.short_metadata and len(rows) > 1:
                rows.pop()
            return json.dumps(rows), 0
        if command[:3] == ["image", "rm", "--no-prune"]:
            if self.first_removal_metadata is None:
                self.first_removal_metadata = set(self.inspections)
            self.removals.append(command)
            return "", 0
        raise AssertionError("Unexpected Engine command in retirement proof.")


class ImageRetirementOrchestrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        product = self.root / "products/default/provider-deployment.toml"
        product.parent.mkdir(parents=True)
        product.write_text("public product declaration\n")
        self.old = _image(1)
        self.other = _image(2, role="runner")
        self.ports = RecordingImagePorts(self.root, [self.old, self.other])

    def run_retirement(self):
        with patch.dict(os.environ, {"MAGNET_DOCKER_ENDPOINT": "unix:///fixture.sock"}), \
                patch.object(_RETIRE["subprocess"], "run", self.ports), redirect_stdout(io.StringIO()):
            _RETIRE["retire"](self.root)

    def unfinished_build(self, engine="unix:///fixture.sock"):
        run = allocate_run(
            self.root, "build",
            {"profile": "provider-default", "engine": engine, "revision": "f" * 40, "dependencies": []},
            "images.json",
        )
        (run / "inputs/image-id").write_text(self.old["Id"] + "\n")
        return run

    def test_unfinished_build_without_iid_refuses_before_inspection(self):
        run = self.unfinished_build()
        (run / "inputs/image-id").unlink()
        with self.assertRaisesRegex(RuntimeError, "unfinished"):
            self.run_retirement()
        self.assertEqual([], self.ports.calls)

    def test_unfinished_installer_iid_does_not_authorize_retirement(self):
        run = self.unfinished_build()
        (run / "inputs/installer-image-id").write_text(self.other["Id"] + "\n")
        with self.assertRaisesRegex(RuntimeError, "unfinished"):
            self.run_retirement()
        self.assertEqual([], self.ports.calls)

    def test_unfinished_acquisition_refuses_before_inspection(self):
        allocate_run(self.root, "acquire", {
            "profile": "wheels", "engine": "unix:///fixture.sock", "revision": "f" * 40, "dependencies": []
        }, "wheelhouse.json")
        with self.assertRaisesRegex(RuntimeError, "unfinished"):
            self.run_retirement()
        self.assertEqual([], self.ports.calls)

    def test_unknown_engine_refuses_before_inspection(self):
        self.unfinished_build(engine=None)
        with self.assertRaisesRegex(RuntimeError, "unfinished"):
            self.run_retirement()
        self.assertEqual([], self.ports.calls)

    def test_other_engine_unfinished_run_does_not_pin_this_engine(self):
        self.unfinished_build(engine="unix:///other.sock")
        self.run_retirement()
        self.assertEqual({self.old["Id"], self.other["Id"]}, {call[-1] for call in self.ports.removals})

    def test_completed_output_does_not_permanently_pin_an_unborrowed_old_image(self):
        run = self.unfinished_build()
        complete_run(self.root, run, {"images": [{"id": self.old["Id"], "tag": "magnet-deploy/provider-default:local"}]}, "success")
        self.run_retirement()
        self.assertEqual({item[-1] for item in self.ports.removals}, {self.old["Id"], self.other["Id"]})

    def test_bad_unfinished_iid_refuses_all_image_removal(self):
        run = self.unfinished_build()
        (run / "inputs/image-id").write_text("incomplete")
        with self.assertRaisesRegex(RuntimeError, "unfinished"):
            self.run_retirement()
        self.assertEqual([], self.ports.calls)

    def test_missing_selected_endpoint_refuses_before_inspection(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(_RETIRE["subprocess"], "run", self.ports):
            with self.assertRaises(_REFUSED):
                _RETIRE["retire"](self.root)
        self.assertEqual(self.ports.calls, [])

    def saved_recipe(self):
        recipe = self.root / "secrets/deployments/stopped/bundles/generation-retained/compose.yml"
        recipe.parent.mkdir(parents=True)
        recipe.write_text("private saved recipe contents are parsed by Docker Compose\n")
        return recipe

    def test_saved_recipe_keeps_a_stopped_deployments_old_image(self):
        recipe = self.saved_recipe()
        self.ports.recipe_images = [self.old["Id"]]
        self.run_retirement()
        self.assertEqual(self.ports.removals, [["image", "rm", "--no-prune", self.other["Id"]]])
        compose, = (call for call in self.ports.calls if call[:2] == ["docker", "compose"])
        self.assertEqual(compose[compose.index("--file") + 1], str(recipe))
        self.assertIn("--no-interpolate", compose)
        self.assertEqual(compose[-1], "--images")
        self.assertEqual(self.ports.containers, {})

    def test_missing_retained_recipe_blocks_all_deletion(self):
        self.saved_recipe().unlink()
        with self.assertRaises(_REFUSED):
            self.run_retirement()
        self.assertEqual(self.ports.removals, [])

    def test_unreadable_retained_recipe_blocks_all_deletion(self):
        self.saved_recipe().chmod(0)
        with self.assertRaises(_REFUSED):
            self.run_retirement()
        self.assertEqual(self.ports.removals, [])

    def test_unreadable_deployment_directory_cannot_hide_preserved_images(self):
        self.saved_recipe()
        (self.root / "secrets/deployments/stopped").chmod(0)
        with self.assertRaises(_REFUSED):
            self.run_retirement()
        self.assertEqual(self.ports.removals, [])

    def test_empty_selected_recipe_image_reply_is_not_an_empty_protection_set(self):
        self.saved_recipe()
        with self.assertRaises(_REFUSED):
            self.run_retirement()
        self.assertEqual(self.ports.removals, [])

    def test_failed_engine_inventory_refuses_without_publishing_its_private_diagnostic(self):
        self.ports.ps_failure = 17
        with self.assertRaises(_REFUSED) as caught:
            self.run_retirement()
        self.assertEqual(self.ports.removals, [])
        self.assertNotIn(_PRIVATE, str(caught.exception))

    def test_incomplete_image_inspection_blocks_every_removal(self):
        self.ports.short_metadata = True
        with self.assertRaises(_REFUSED):
            self.run_retirement()
        self.assertEqual(self.ports.removals, [])

    def test_fresh_container_borrower_keeps_an_image_selected_by_initial_inventory(self):
        self.ports.fresh_borrowers.add(self.old["Id"])
        self.run_retirement()
        self.assertEqual(self.ports.removals, [["image", "rm", "--no-prune", self.other["Id"]]])

    def test_alias_added_after_planning_keeps_the_image(self):
        self.ports.fresh_aliases.add(self.old["Id"])
        self.run_retirement()
        self.assertEqual(self.ports.removals, [["image", "rm", "--no-prune", self.other["Id"]]])

    def test_malformed_fresh_alias_metadata_refuses_without_removing_an_image(self):
        for value in (None, 17, True):
            with self.subTest(returned_type=type(value).__name__):
                self.ports = RecordingImagePorts(self.root, [self.old, self.other])
                self.ports.fresh_metadata[self.old["Id"]] = value
                with self.assertRaises(_REFUSED):
                    self.run_retirement()
                self.assertEqual(self.ports.removals, [])

    def test_all_metadata_precedes_first_removal_and_requests_use_immutable_ids_without_force(self):
        self.run_retirement()
        self.assertEqual(self.ports.first_removal_metadata, {self.old["Id"], self.other["Id"]})
        self.assertEqual(
            self.ports.removals,
            [["image", "rm", "--no-prune", identifier] for identifier in sorted((self.old["Id"], self.other["Id"]))],
        )

    def test_committed_product_absent_from_worktree_still_protects_its_current_image(self):
        product = "removed_on_disk"
        input_id = "sha256:" + "c" * 64
        image = _image(3, input_id=input_id)
        self.ports.images[image["Id"]] = image
        self.ports.catalogue.append(f"products/{product}/provider-deployment.toml")
        self.ports.product_inputs[product] = input_id
        self.assertFalse((self.root / "products" / product).exists())
        self.run_retirement()
        self.assertNotIn(["image", "rm", "--no-prune", image["Id"]], self.ports.removals)
        self.assertEqual(len(self.ports.removals), 2)

    def test_committed_runner_absent_from_worktree_still_protects_its_current_image(self):
        runner = "e_02_ch_nmrexp"
        input_id = "sha256:" + "c" * 64
        image = _image(3, role="runner", input_id=input_id)
        image["Config"]["Labels"]["io.magnet.runner.ref"] = runner
        image["Config"]["Labels"]["io.magnet.runner.contract-id"] = "magnet.e02.runner.v3"
        image["RepoTags"] = [f"magnet-deploy/runner/{runner}/cpu-x86_64:inputs-" + "c" * 64]
        self.ports.images[image["Id"]] = image
        self.ports.add_runner(runner)
        self.ports.runner_inputs[(runner, "cpu-x86_64")] = input_id
        self.assertFalse((self.root / "models" / runner).exists())
        self.run_retirement()
        self.assertNotIn(["image", "rm", "--no-prune", image["Id"]], self.ports.removals)
        self.assertEqual(len(self.ports.removals), 2)
