"""Render the reviewed nmr-api schema projection from a pinned source snapshot."""

from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
import shutil

from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes


SCHEMA_SOURCE_DIRECTORY = Path("nmr_api/provider/schemas")
SCHEMA_FILENAMES = (
    "execution_attempt_complete_command_request.v1.schema.json",
    "execution_attempt_complete_response.v1.schema.json",
    "execution_attempt_fail_command_request.v1.schema.json",
    "execution_attempt_fail_response.v1.schema.json",
    "execution_attempt_start_request.v1.schema.json",
    "execution_attempt_start_response.v1.schema.json",
    "job_input_read_response.v1.schema.json",
    "jobs_list_response.v1.schema.json",
)


def render(*, source_root: Path, output_parent: Path, source_revision: str) -> Path:
    """Create one complete projection beneath an empty output parent."""

    if output_parent.exists() and any(output_parent.iterdir()):
        raise ValueError("output parent must be empty")
    output_root = output_parent / "nmr_api_v1"
    schema_output = output_root / "schemas"
    schema_output.mkdir(parents=True)

    entries: list[dict[str, object]] = []
    source_directory = source_root / SCHEMA_SOURCE_DIRECTORY
    actual_files = {
        path.name
        for path in source_directory.iterdir()
        if path.is_file() and not path.is_symlink() and path.suffix == ".json"
    }
    if actual_files != set(SCHEMA_FILENAMES):
        raise ValueError("upstream provider schema closure differs from the pinned set")

    for filename in SCHEMA_FILENAMES:
        source = source_directory / filename
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"upstream schema is not a regular file: {filename}")
        raw = source.read_bytes()
        if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
            raise ValueError(f"upstream schema must end with one LF: {filename}")
        document = parse_canonical_json_bytes(raw[:-1])
        if type(document) is not dict or type(document.get("$id")) is not str:
            raise ValueError(f"upstream schema has no exact $id: {filename}")
        if document.get("$schema") != "https://json-schema.org/draft/2020-12/schema":
            raise ValueError(f"upstream schema uses an unexpected draft: {filename}")

        destination = schema_output / filename
        shutil.copyfile(source, destination, follow_symlinks=False)
        destination.chmod(0o644)
        entries.append(
            {
                "byte_length": len(raw),
                "local_path": f"schemas/{filename}",
                "schema_id": document["$id"],
                "sha256": "sha256:" + sha256(raw).hexdigest(),
                "source_path": (SCHEMA_SOURCE_DIRECTORY / filename).as_posix(),
            }
        )

    manifest = {
        "schema_id": "magnet.upstream.nmr_api_v1.v1",
        "schemas": entries,
        "source_revision": source_revision,
    }
    manifest_path = output_root / "manifest.json"
    manifest_path.write_bytes(canonical_json_bytes(manifest) + b"\n")
    manifest_path.chmod(0o644)
    return output_root


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output-parent", required=True, type=Path)
    parser.add_argument("--source-revision", required=True)
    args = parser.parse_args()
    if len(args.source_revision) != 40 or any(
        character not in "0123456789abcdef" for character in args.source_revision
    ):
        parser.error("--source-revision must be 40 lowercase hexadecimal characters")
    render(
        source_root=args.source,
        output_parent=args.output_parent,
        source_revision=args.source_revision,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
