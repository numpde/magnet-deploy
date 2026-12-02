#!/usr/bin/env python3
"""Retire only obsolete, positively owned images from one canonical checkout."""

import fcntl
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import resource
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "make"))
from work import read_image_id, run_lock, run_snapshot


class RetirementRefused(RuntimeError):
    pass


_ID = re.compile(r"sha256:[0-9a-f]{64}")
_COORDINATE = re.compile(r"[a-z0-9][a-z0-9_]*")


def select_images(images, protected, current_inputs, test_base):
    """Select immutable IDs; unfamiliar ownership or aliases retain the image."""
    selected = []
    seen = set()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    for image in images:
        if not isinstance(image, dict) or not isinstance(image.get("Id"), str) or not _ID.fullmatch(image["Id"]):
            raise RetirementRefused("Docker returned an invalid image identity; no complete retirement plan was established.")
        identifier = image["Id"]
        created = image.get("Created")
        try:
            if not isinstance(created, str):
                raise ValueError
            created = datetime.fromisoformat(created)
            if created.utcoffset() is None:
                raise ValueError
        except (ValueError, OverflowError):
            raise RetirementRefused("Image creation time is missing or invalid; retain the existing images.") from None
        if identifier in seen:
            raise RetirementRefused("Docker returned duplicate image metadata; no complete retirement plan was established.")
        seen.add(identifier)
        config = image.get("Config")
        if not isinstance(config, dict):
            raise RetirementRefused("Docker returned incomplete image configuration; retain the existing images.")
        labels = config.get("Labels")
        if labels is None:
            labels = {}
        if "RepoTags" not in image or "RepoDigests" not in image:
            raise RetirementRefused("Docker omitted image alias metadata; retain the existing images.")
        tags, digests = image["RepoTags"], image["RepoDigests"]
        if (not isinstance(labels, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in labels.items())
                or any(value is not None and (not isinstance(value, list) or any(not isinstance(item, str) for item in value)) for value in (tags, digests))):
            raise RetirementRefused("Docker returned malformed image labels or aliases; retain the existing images.")
        tags, digests = tags or [], digests or []
        if identifier in protected or len(tags) > 1:
            continue
        # Containerd records a repository digest even for locally built images.
        # Admit only the sole tag's own image ID; role-specific checks below
        # still establish that the tag belongs to this checkout's image family.
        if digests and (len(tags) != 1 or digests != [tags[0].rsplit(":", 1)[0] + "@" + identifier]):
            continue
        input_id = labels.get("io.magnet.image.input-id")
        role = labels.get("io.magnet.image.role")
        if input_id is not None and not _ID.fullmatch(input_id):
            raise RetirementRefused("An owned image has an invalid input identity; retain the existing images.")
        if created > cutoff:
            continue
        if input_id is not None:
            if input_id in current_inputs:
                continue
            if labels.get("io.magnet.provider.contract-inventory.v2"):
                reference = "magnet-deploy/provider:inputs-" + input_id[7:]
            else:
                runner, target = labels.get("io.magnet.runner.ref"), labels.get("io.magnet.runner.target")
                if not isinstance(runner, str) or not _COORDINATE.fullmatch(runner) or not isinstance(target, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", target) or not labels.get("io.magnet.runner.contract-id"):
                    continue
                reference = f"magnet-deploy/runner/{runner}/{target}:inputs-{input_id[7:]}"
            if not tags or tags == [reference]:
                selected.append(identifier)
        elif role in {"test", "installer"}:
            if not tags:
                selected.append(identifier)
        elif role == "test-base":
            if test_base in tags:
                continue
            if not tags or re.fullmatch(r"magnet-deploy/python-test-base:[0-9a-f]{64}", tags[0]):
                selected.append(identifier)
    return selected


def image_ids(raw, description, *, allow_empty=True):
    values = raw.splitlines()
    if (not allow_empty and not values) or any(not _ID.fullmatch(value) for value in values):
        raise RetirementRefused(f"{description} did not provide complete immutable image IDs; retain the existing images.")
    return values


def require_directory(path):
    if path.is_symlink() or not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
        raise RetirementRefused("A retained deployment directory is unreadable or not in its original location; retain its images.")


def staged_images(root):
    """Protect the builder's actual IID while its effects remain unsettled."""
    protected = set()
    try:
        with run_lock(root) as parent:
            entries, _protected_runs = run_snapshot(parent)
            for name, (directory, request, _facts, _completed) in entries.items():
                if not name.endswith(".in-progress") or request["operation"] not in {"build", "acquire"}:
                    continue
                inputs = directory / "inputs"
                for receipt in (inputs / "image-id", inputs / "installer-image-id", *inputs.glob("installer-image-id-*")):
                    if receipt.exists() or receipt.is_symlink():
                        protected.add(read_image_id(receipt))
    except (OSError, ValueError, KeyError, TypeError) as cause:
        raise RetirementRefused("Unfinished build receipts cannot be read; retain images and inspect this checkout's tmp build records.") from cause
    return protected


def retire(root):
    deadline = time.monotonic() + 180
    removed = 0
    endpoint = os.environ.get("MAGNET_DOCKER_ENDPOINT")
    if not endpoint:
        raise RetirementRefused("No Docker endpoint was selected; run the retirement target through make.")

    def run(arguments, description):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RetirementRefused("Image retirement reached its three-minute deadline; inspect the remaining images and retry this target.")
        # Bound captured metadata without publishing private Compose diagnostics.
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
            try:
                result = subprocess.run(
                    arguments, stdout=output, stderr=error, timeout=min(30, remaining), check=False,
                    preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024)),
                )
            except subprocess.TimeoutExpired:
                raise RetirementRefused(f"{description} timed out; its outcome is unconfirmed. Inspect images before retrying retirement.") from None
            except OSError as failure:
                raise RetirementRefused(f"{description} could not start (OS error {failure.errno}); check the required command and checkout access.") from None
            if result.returncode:
                raise RetirementRefused(f"{description} failed with client return code {result.returncode}; retirement is incomplete.")
            output.seek(0)
            raw = output.read(16 * 1024 * 1024 + 1)
            if len(raw) >= 16 * 1024 * 1024:
                raise RetirementRefused(f"{description} exceeded its metadata limit; retain the remaining images.")
            try:
                return raw.decode("utf-8")
            except UnicodeError:
                raise RetirementRefused(f"{description} returned invalid text; retain the remaining images.") from None

    def docker(description, *arguments):
        return run(["docker", "--host", endpoint, *arguments], description)

    test_base = run([str(root / "scripts/test-base-image.sh")], "Current test-base selection").strip()
    if not re.fullmatch(r"magnet-deploy/python-test-base:[0-9a-f]{64}", test_base):
        raise RetirementRefused("The current test-base identity is incomplete; retain existing images.")
    current = set()
    revision = run(["git", "-C", str(root), "rev-parse", "HEAD"], "Source revision inspection").strip()
    catalogue = run(["git", "-C", str(root), "ls-tree", "-r", "--name-only", revision, "--", "products", "models"], "Committed image catalogue")
    paths = set(catalogue.splitlines())
    for path in sorted(paths):
        parts = path.split("/")
        if len(parts) == 3 and parts[0] == "products" and parts[2] == "provider-deployment.toml":
            current.update(image_ids(run([str(root / "scripts/image-build-inputs.sh"), "id", "provider", revision, "linux/amd64", parts[1]], "Provider input selection"), "Provider input selection", allow_empty=False))
        elif len(parts) == 6 and parts[0] == "models" and parts[2:4] == ["runner", "targets"] and parts[5] == "Dockerfile.lock":
            if f"models/{parts[1]}/runner/pyproject.toml" not in paths or path + ".dockerignore" not in paths:
                raise RetirementRefused("A committed runner target declaration is incomplete; retain existing images.")
            current.update(image_ids(run([str(root / "scripts/image-build-inputs.sh"), "id", "runner", revision, "linux/amd64", parts[1], parts[4]], "Runner input selection"), "Runner input selection", allow_empty=False))
    if not current:
        raise RetirementRefused("No committed image inputs were established; retain existing images.")
    protected = staged_images(root)
    secrets = root / "secrets"
    deployments = secrets / "deployments"
    if secrets.exists() or secrets.is_symlink():
        require_directory(secrets)
    if deployments.exists() or deployments.is_symlink():
        require_directory(deployments)
        for deployment in sorted(deployments.iterdir()):
            require_directory(deployment)
            bundles = deployment / "bundles"
            if not bundles.exists() and not bundles.is_symlink():
                continue
            require_directory(bundles)
            for bundle in sorted(bundles.glob("generation-*")):
                require_directory(bundle)
                recipe = bundle / "compose.yml"
                if recipe.is_symlink() or not recipe.is_file() or not os.access(recipe, os.R_OK):
                    raise RetirementRefused("A retained deployment recipe is missing or unreadable; retain its images.")
                raw = docker("Reading retained deployment images", "compose", "--env-file", "/dev/null", "--project-name", "magnet-image-retirement", "--project-directory", str(root), "--file", str(recipe), "config", "--no-interpolate", "--images")
                protected.update(image_ids(raw, "Retained deployment recipe", allow_empty=False))
    containers = docker("Listing existing containers", "ps", "--all", "--quiet", "--no-trunc").splitlines()
    if any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in containers):
        raise RetirementRefused("Docker returned an incomplete container inventory; retain existing images.")
    for offset in range(0, len(containers), 64):
        batch = containers[offset:offset + 64]
        values = image_ids(docker("Reading container image references", "inspect", "--type", "container", "--format", "{{.Image}}", *batch), "Container image inventory", allow_empty=False)
        if len(values) != len(batch):
            raise RetirementRefused("Container image inspection was incomplete; retain existing images.")
        protected.update(values)
    owned = set()
    for label in ("io.magnet.image.input-id", "io.magnet.image.role"):
        owned.update(image_ids(docker("Listing owned images", "image", "ls", "--all", "--quiet", "--no-trunc", "--filter", "label=" + label), "Owned image inventory"))
    selected = []
    owned = sorted(owned)
    for offset in range(0, len(owned), 64):
        batch = owned[offset:offset + 64]
        try:
            values = json.loads(docker("Reading owned image metadata", "image", "inspect", *batch))
        except ValueError:
            raise RetirementRefused("Image inspection returned invalid metadata; retain existing images.") from None
        if (not isinstance(values, list) or len(values) != len(batch)
                or any(not isinstance(value, dict) or not isinstance(value.get("Id"), str) for value in values)
                or {value["Id"] for value in values} != set(batch)):
            raise RetirementRefused("Image inspection was incomplete; retain existing images.")
        selected.extend(select_images(values, protected, current, test_base))
    for identifier in selected:
        if docker("Rechecking image borrowers", "ps", "--all", "--quiet", "--no-trunc", "--filter", "ancestor=" + identifier).strip():
            continue
        # Re-admit aliases after the complete plan; Docker owns later conflicts.
        value = json.loads(docker("Rechecking image aliases", "image", "inspect", identifier))
        if not isinstance(value, list):
            raise RetirementRefused("Image alias reinspection returned incomplete metadata; retain the remaining images.")
        if select_images(value, protected, current, test_base) != [identifier]:
            continue
        docker("Removing an obsolete image", "image", "rm", "--no-prune", identifier)
        removed += 1
    print(f"Retired {removed} obsolete owned images; current, selected and container-referenced images were preserved.")


def main():
    root = Path(__file__).resolve().parent.parent
    try:
        if len(sys.argv) != 1:
            raise RetirementRefused("Use make packages/images/retire without additional arguments.")
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RetirementRefused("Image work is busy in this checkout; retry after the build, deployment or retirement finishes.") from None
            retire(root)
        finally:
            os.close(descriptor)
        return 0
    except (RetirementRefused, OSError, ValueError) as failure:
        message = str(failure) if isinstance(failure, RetirementRefused) else "required retirement metadata could not be read; retain remaining images."
        print("Cannot complete image retirement: " + message + " Retry make packages/images/retire; earlier removals are not rolled back.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
