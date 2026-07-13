"""Render the reviewed nmr-api contract projection from a pinned source snapshot."""

from __future__ import annotations

import argparse
import ast
from hashlib import sha256
from pathlib import Path
import shutil

from magnet_provider.canonical_json import canonical_json_bytes, parse_canonical_json_bytes


SCHEMA_SOURCE_DIRECTORY = Path("nmr_api/provider/schemas")
ROUTES_SOURCE = Path("nmr_api/provider/routes.py")
ROUTE_FACT_SPECS = (
    (
        "EXECUTION_ATTEMPT_START_ROUTE",
        "execution_attempt_start",
        b"/provider/v1/execution-attempts/start",
        "PROVIDER_EXECUTION_ATTEMPT_START_REQUEST_SCHEMA_ID",
    ),
    (
        "EXECUTION_ATTEMPT_COMPLETE_ROUTE",
        "execution_attempt_complete",
        b"/provider/v1/execution-attempts/complete",
        "PROVIDER_EXECUTION_ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID",
    ),
    (
        "EXECUTION_ATTEMPT_FAIL_ROUTE",
        "execution_attempt_fail",
        b"/provider/v1/execution-attempts/fail",
        "PROVIDER_EXECUTION_ATTEMPT_FAIL_REQUEST_SCHEMA_ID",
    ),
)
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

    route_facts = _render_route_facts(
        source_root=source_root,
        output_root=output_root,
    )

    manifest = {
        "route_facts": route_facts,
        "schema_id": "magnet.upstream.nmr_api_v1.v1",
        "schemas": entries,
        "source_revision": source_revision,
    }
    manifest_path = output_root / "manifest.json"
    manifest_path.write_bytes(canonical_json_bytes(manifest) + b"\n")
    manifest_path.chmod(0o644)
    return output_root


def _render_route_facts(
    *,
    source_root: Path,
    output_root: Path,
) -> list[dict[str, object]]:
    """Project only the three request-body ceilings consumed by attempt values."""

    source = source_root / ROUTES_SOURCE
    if source.is_symlink() or not source.is_file():
        raise ValueError("upstream routes source is not a regular file")
    tree = ast.parse(source.read_bytes(), filename=ROUTES_SOURCE.as_posix())
    expected_assignments = {spec[0] for spec in ROUTE_FACT_SPECS}
    assignment_pairs = [
        (node.targets[0].id, node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in expected_assignments
    ]
    assignments = dict(assignment_pairs)
    if (
        len(assignment_pairs) != len(expected_assignments)
        or set(assignments) != expected_assignments
    ):
        raise ValueError("upstream attempt route assignments have drifted")

    output: list[dict[str, object]] = []
    for assignment_name, route_name, raw_path, request_schema_id in ROUTE_FACT_SPECS:
        call = assignments[assignment_name]
        if not isinstance(call, ast.Call):
            raise ValueError(f"upstream {route_name} route assignment has drifted")
        maximum = _require_route_call(
            call,
            route_name=route_name,
            raw_path=raw_path,
            request_schema_id=request_schema_id,
        )
        fact_path = Path(f"route_facts/{route_name}.v1.json")
        document = {
            "max_body_bytes": maximum,
            "route_name": route_name,
            "schema_id": f"magnet.upstream.nmr_api_v1.{route_name}_route.v1",
        }
        raw = canonical_json_bytes(document) + b"\n"
        destination = output_root / fact_path
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(raw)
        destination.chmod(0o644)
        output.append(
            {
                "byte_length": len(raw),
                "local_path": fact_path.as_posix(),
                "route_name": route_name,
                "sha256": "sha256:" + sha256(raw).hexdigest(),
                "source_path": ROUTES_SOURCE.as_posix(),
            }
        )
    return output


def _require_route_call(
    call: ast.Call,
    *,
    route_name: str,
    raw_path: bytes,
    request_schema_id: str,
) -> int:
    """Return one route's body ceiling or reject identity/source drift."""

    if call.args:
        raise ValueError(f"upstream {route_name} route uses positional arguments")
    if not isinstance(call.func, ast.Name) or call.func.id != "ProviderRouteContract":
        raise ValueError(f"upstream {route_name} route constructor has drifted")
    keywords = {
        keyword.arg: keyword.value
        for keyword in call.keywords
        if keyword.arg is not None
    }
    if len(keywords) != len(call.keywords):
        raise ValueError(f"upstream {route_name} route uses expanded keywords")
    expected_literals = {
        "name": route_name,
        "method": "POST",
        "raw_path": raw_path,
        "requires_content_digest": True,
    }
    for name, expected in expected_literals.items():
        value = keywords.get(name)
        if (
            not isinstance(value, ast.Constant)
            or type(value.value) is not type(expected)
            or value.value != expected
        ):
            raise ValueError(f"upstream {route_name} route {name} has drifted")
    request_schema = keywords.get("request_schema_id")
    if (
        not isinstance(request_schema, ast.Name)
        or request_schema.id != request_schema_id
    ):
        raise ValueError(f"upstream {route_name} route request schema has drifted")
    maximum = keywords.get("max_body_bytes")
    if (
        not isinstance(maximum, ast.Constant)
        or type(maximum.value) is not int
        or maximum.value < 1
    ):
        raise ValueError(f"upstream {route_name} route body ceiling has drifted")

    return maximum.value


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
