"""Render the reviewed nmr-api contract projection from a pinned source snapshot."""

from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import shutil

from magnet_provider.canonical_json import (
    canonical_json_bytes,
    parse_canonical_json_bytes,
)


SCHEMA_SOURCE_DIRECTORY = Path("nmr_api/provider/schemas")
ROUTES_SOURCE = Path("nmr_api/provider/routes.py")


@dataclass(frozen=True, slots=True)
class _RouteFactSpec:
    assignment_name: str
    route_name: str


ROUTE_FACT_SPECS = (
    _RouteFactSpec(
        assignment_name="JOB_INPUT_READ_ROUTE",
        route_name="job_input_read",
    ),
    _RouteFactSpec(
        assignment_name="EXECUTION_ATTEMPT_START_ROUTE",
        route_name="execution_attempt_start",
    ),
    _RouteFactSpec(
        assignment_name="EXECUTION_ATTEMPT_COMPLETE_ROUTE",
        route_name="execution_attempt_complete",
    ),
    _RouteFactSpec(
        assignment_name="EXECUTION_ATTEMPT_FAIL_ROUTE",
        route_name="execution_attempt_fail",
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
    """Project the four fixed route profiles consumed by the HTTP adapter."""

    source = source_root / ROUTES_SOURCE
    if source.is_symlink() or not source.is_file():
        raise ValueError("upstream routes source is not a regular file")
    tree = ast.parse(source.read_bytes(), filename=ROUTES_SOURCE.as_posix())
    expected_assignments = {spec.assignment_name for spec in ROUTE_FACT_SPECS}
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
    for spec in ROUTE_FACT_SPECS:
        call = assignments[spec.assignment_name]
        if not isinstance(call, ast.Call):
            raise ValueError(
                f"upstream {spec.route_name} route assignment has drifted"
            )
        document = _require_route_call(call, spec=spec)
        fact_path = Path(f"route_facts/{spec.route_name}.v1.json")
        document = {
            **document,
            "schema_id": (
                f"magnet.upstream.nmr_api_v1.{spec.route_name}_route.v1"
            ),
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
                "route_name": spec.route_name,
                "sha256": "sha256:" + sha256(raw).hexdigest(),
                "source_path": ROUTES_SOURCE.as_posix(),
            }
        )
    return output


def _require_route_call(
    call: ast.Call,
    *,
    spec: _RouteFactSpec,
) -> dict[str, object]:
    """Measure the literals consumed by the provider HTTP adapter."""

    if (
        call.args
        or not isinstance(call.func, ast.Name)
        or call.func.id != "ProviderRouteContract"
    ):
        raise ValueError(f"upstream {spec.route_name} route constructor has drifted")
    keywords = {
        keyword.arg: keyword.value
        for keyword in call.keywords
        if keyword.arg is not None
    }
    if len(keywords) != len(call.keywords):
        raise ValueError(f"upstream {spec.route_name} route keywords have drifted")

    if _literal_keyword(keywords, "name") != spec.route_name:
        raise ValueError(f"upstream {spec.route_name} route identity has drifted")

    method = _literal_keyword(keywords, "method")
    raw_path = _literal_keyword(keywords, "raw_path")
    requires_content_digest = _literal_keyword(
        keywords, "requires_content_digest"
    )
    maximum_body = _literal_keyword(keywords, "max_body_bytes")
    maximum_query = _literal_keyword(keywords, "max_query_bytes")
    request_content_type = _literal_keyword(keywords, "request_content_type")
    response_content_type = _literal_keyword(keywords, "response_content_type")
    if (
        type(method) is not str
        or not method
        or not method.isascii()
        or type(raw_path) is not bytes
        or not raw_path.startswith(b"/")
        or not _is_nonempty_ascii_bytes(raw_path)
        or type(requires_content_digest) is not bool
        or type(maximum_body) is not int
        or maximum_body < 0
        or type(maximum_query) is not int
        or maximum_query < 0
        or not _is_optional_ascii_bytes(request_content_type)
        or not _is_nonempty_ascii_bytes(response_content_type)
        or requires_content_digest != (request_content_type is not None)
    ):
        raise ValueError(f"upstream {spec.route_name} route policy has drifted")
    return {
        "max_body_bytes": maximum_body,
        "max_query_bytes": maximum_query,
        "method": method,
        "raw_path": raw_path.decode("ascii"),
        "request_content_type": (
            None
            if request_content_type is None
            else request_content_type.decode("ascii")
        ),
        "requires_content_digest": requires_content_digest,
        "response_content_type": response_content_type.decode("ascii"),
        "route_name": spec.route_name,
    }


_MISSING = object()


def _literal_keyword(
    keywords: dict[str, ast.expr],
    name: str,
) -> object:
    value = keywords.get(name)
    if value is None:
        raise ValueError(f"upstream route is missing {name}")
    parsed = _literal_or_missing(value)
    if parsed is _MISSING:
        raise ValueError(f"upstream route {name} is not literal")
    return parsed


def _literal_or_missing(value: ast.expr | None) -> object:
    if value is None:
        return _MISSING
    try:
        return ast.literal_eval(value)
    except (TypeError, ValueError, SyntaxError):
        return _MISSING


def _is_nonempty_ascii_bytes(value: object) -> bool:
    if type(value) is not bytes or not value:
        return False
    try:
        value.decode("ascii")
    except UnicodeDecodeError:
        return False
    return True


def _is_optional_ascii_bytes(value: object) -> bool:
    return value is None or _is_nonempty_ascii_bytes(value)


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
