"""Render and verify the exact E01 runner component projection."""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
from pathlib import Path
import platform
import re
import tempfile

from magnet_provider.canonical_json import (
    JsonValue,
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.e01.runner_session import (
    GENERATE_REQUEST_SCHEMA_ID,
    GENERATE_RESPONSE_SCHEMA_ID,
    MAX_FRAME_BYTES,
    READY_SCHEMA_ID,
)


COMPONENT_SCHEMA_ID = "magnet.e01.runner.component.v1"
_SHA256_LINE = re.compile(r"(?P<digest>[0-9a-f]{64})  (?P<path>[^\r\n]+)")

# Runtime paths are stable component facts; source paths are only checkout
# locations used to produce them. Keeping this map here makes the projection,
# image layout, and runtime verifier share one authority.
_COMMON_FILES = {
    "magnet_provider/__init__.py": "magnet_provider/__init__.py",
    "magnet_provider/canonical_json.py": "magnet_provider/canonical_json.py",
    "magnet_provider/e01/__init__.py": "magnet_provider/e01/__init__.py",
    "magnet_provider/e01/runner_session.py": "magnet_provider/e01/runner_session.py",
    "runner/checkpoint-inference-entrypoint.sh": (
        "models/e_01_jvae_nmrexp/runner/checkpoint-inference-entrypoint.sh"
    ),
    "runner/checkpoint-inference-inputs.sha256": (
        "models/e_01_jvae_nmrexp/runner/checkpoint-inference-inputs.sha256"
    ),
    "runner/component_projection.py": (
        "models/e_01_jvae_nmrexp/runner/component_projection.py"
    ),
    "runner/magnet-closure.sha256": (
        "models/e_01_jvae_nmrexp/runner/magnet-closure.sha256"
    ),
    "runner/owner_session_supervisor.py": (
        "models/e_01_jvae_nmrexp/runner/owner_session_supervisor.py"
    ),
    "runner/serving_worker.py": (
        "models/e_01_jvae_nmrexp/runner/serving_worker.py"
    ),
}

_TARGETS = {
    "cpu-x86_64": {
        "python": "3.12.12",
        "torch": "2.12.0+cpu",
        "requirements": "models/e_01_jvae_nmrexp/runner/targets/cpu-x86_64/requirements.lock",
    },
}

_MODEL_ARTIFACTS = {
    "checkpoint": (
        "magnet/stairway/e_01_jvae_nmrexp/runs/proart/"
        "e01_probeG2_10a_surv_sig10_nmr5_from04a-20260705-164240/checkpoints/"
        "last-epoch=0001-val_loss_avg=0.337886.pt"
    ),
    "multiplicity_vocabulary": (
        "magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/"
        "20260205-195935/mult_vocab.json"
    ),
    "numeric_normalization": (
        "magnet/stairway/e_01_jvae_nmrexp/pretrain/nmr_numeric_trafo/"
        "data=nmrexp_hq_1h__20260216-185145/"
        "20260621-095850__git=7955694c__dirty=0/"
        "phase=train__groups=host=pretrain__details=none/"
        "nmr_numeric_normalization.json"
    ),
    "run_config": (
        "magnet/stairway/e_01_jvae_nmrexp/runs/proart/"
        "e01_probeG2_10a_surv_sig10_nmr5_from04a-20260705-164240/config.yaml"
    ),
    "solvent_vocabulary": (
        "magnet/datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/"
        "20260205-195935/solvent_vocab.json"
    ),
    "tokenizer_inventory": (
        "magnet/datasets/grimace_py_token_inventory/"
        "tokenizer=grimace-py-0.1.10__sample=all__"
        "GrimaceInventoryParams=83e4a34dacb6__InventoryRunConfig=db6322c52202/"
        "nmrexp_smiles_only/canon_smiles.json"
    ),
}


class ComponentProjectionError(ValueError):
    pass


def render_projection(repo_root: Path, target: str) -> bytes:
    declaration = _target(target)
    files = dict(_COMMON_FILES)
    files[f"runner/targets/{target}/requirements.lock"] = declaration["requirements"]

    artifact_manifest_path = repo_root / _COMMON_FILES[
        "runner/checkpoint-inference-inputs.sha256"
    ]
    manifest_paths = _manifest_paths(artifact_manifest_path.read_text(encoding="ascii"))
    if manifest_paths != set(_MODEL_ARTIFACTS.values()):
        raise ComponentProjectionError(
            "checkpoint artifact manifest and component roles differ"
        )

    projection: JsonValue = {
        "files": {
            runtime_path: _sha256(repo_root / source_path)
            for runtime_path, source_path in files.items()
        },
        "frame_max_bytes": MAX_FRAME_BYTES,
        "model_artifacts": dict(_MODEL_ARTIFACTS),
        "protocol": {
            "generate_request": GENERATE_REQUEST_SCHEMA_ID,
            "generate_response": GENERATE_RESPONSE_SCHEMA_ID,
            "ready": READY_SCHEMA_ID,
        },
        "runtime": {
            "python": declaration["python"],
            "torch": declaration["torch"],
        },
        "schema_id": COMPONENT_SCHEMA_ID,
        "target": target,
    }
    return canonical_json_bytes(projection)


def verify_installed_component(component_root: Path, target: str) -> tuple[dict[str, JsonValue], str]:
    """Verify the installed projection and return its facts and fingerprint."""

    projection_path = component_root / f"runner/targets/{target}/component.v1.json"
    raw = projection_path.read_bytes()
    parsed = parse_canonical_json_bytes(raw)
    if type(parsed) is not dict or parsed != _projection_from_runtime(component_root, target):
        raise ComponentProjectionError("installed component projection differs from runtime facts")
    fingerprint = "sha256:" + hashlib.sha256(raw).hexdigest()
    return parsed, fingerprint


def _projection_from_runtime(component_root: Path, target: str) -> dict[str, JsonValue]:
    declaration = _target(target)
    projection_path = component_root / f"runner/targets/{target}/component.v1.json"
    parsed = parse_canonical_json_bytes(projection_path.read_bytes())
    if type(parsed) is not dict:
        raise ComponentProjectionError("component projection must be an object")
    files = parsed.get("files")
    if type(files) is not dict or set(files) != {
        *_COMMON_FILES,
        f"runner/targets/{target}/requirements.lock",
    }:
        raise ComponentProjectionError("component projection file set differs")
    actual_files: dict[str, JsonValue] = {}
    for runtime_path in files:
        actual_files[runtime_path] = _sha256(component_root / runtime_path)

    return {
        "files": actual_files,
        "frame_max_bytes": MAX_FRAME_BYTES,
        "model_artifacts": dict(_MODEL_ARTIFACTS),
        "protocol": {
            "generate_request": GENERATE_REQUEST_SCHEMA_ID,
            "generate_response": GENERATE_RESPONSE_SCHEMA_ID,
            "ready": READY_SCHEMA_ID,
        },
        "runtime": {
            "python": platform.python_version(),
            "torch": importlib.metadata.version("torch"),
        },
        "schema_id": COMPONENT_SCHEMA_ID,
        "target": target,
    }


def _target(target: str) -> dict[str, str]:
    try:
        return _TARGETS[target]
    except KeyError:
        raise ComponentProjectionError(f"unsupported component target: {target}") from None


def _manifest_paths(text: str) -> set[str]:
    paths: set[str] = set()
    for line in text.splitlines():
        match = _SHA256_LINE.fullmatch(line)
        if match is None or match["path"] in paths:
            raise ComponentProjectionError("invalid checkpoint artifact manifest")
        paths.add(match["path"])
    if not paths:
        raise ComponentProjectionError("empty checkpoint artifact manifest")
    return paths


def _sha256(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise ComponentProjectionError(f"component input is not a regular file: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o644)
        os.replace(temporary_name, path)
    finally:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--target", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true")
    action.add_argument("--write", action="store_true")
    arguments = parser.parse_args()

    content = render_projection(arguments.repo_root, arguments.target)
    output = (
        arguments.repo_root
        / f"models/e_01_jvae_nmrexp/runner/targets/{arguments.target}/component.v1.json"
    )
    if arguments.check:
        if not output.is_file() or output.is_symlink() or output.read_bytes() != content:
            raise ComponentProjectionError(f"component projection differs: {output}")
    else:
        _write_atomic(output, content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
