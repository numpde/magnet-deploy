"""Render the reviewed nmr-api contract projection from a pinned source snapshot."""

from __future__ import annotations

import argparse
from hashlib import sha256
from pathlib import Path
import shutil

from magnet_provider.canonical_json import (
    canonical_json_bytes,
    parse_canonical_json_bytes,
)
from magnet_provider.provider_http_contract import PROVIDER_HTTP_CONTRACT_ID


SCHEMA_SOURCE_DIRECTORY = Path("nmr_api/provider/schemas")
OPENAPI_SOURCE = Path("nmr_api/provider/openapi/openapi.v1.json")
ROUTE_NAMES = (
    "provider_hello",
    "jobs_list",
    "job_input_read",
    "execution_attempt_start",
    "execution_attempts_list",
    "execution_attempt_read",
    "execution_attempt_progress",
    "execution_attempt_complete",
    "execution_attempt_fail",
)
SCHEMA_FILENAMES = (
    "execution_attempt_complete_request.v1.schema.json",
    "execution_attempt_complete_response.v1.schema.json",
    "execution_attempt_fail_request.v1.schema.json",
    "execution_attempt_fail_response.v1.schema.json",
    "execution_attempt_progress_request.v1.schema.json",
    "execution_attempt_progress_response.v1.schema.json",
    "execution_attempt_read_response.v1.schema.json",
    "execution_attempt_start_request.v1.schema.json",
    "execution_attempt_start_response.v1.schema.json",
    "execution_attempts_list_response.v1.schema.json",
    "hello_request.v1.schema.json",
    "hello_response.v1.schema.json",
    "job_input_read_response.v1.schema.json",
    "jobs_list_response.v1.schema.json",
    "provider_private_signing.v1.schema.json",
)


def render(*, source_root: Path, output_parent: Path, source_revision: str) -> Path:
    """Create one complete projection beneath an empty output parent."""

    if output_parent.exists() and any(output_parent.iterdir()):
        raise ValueError("output parent must be empty")
    output_root = output_parent / "nmr_api_v1"
    schema_output = output_root / "schemas"
    schema_output.mkdir(parents=True)

    entries: list[dict[str, object]] = []
    schemas: dict[str, dict[str, object]] = {}
    source_directory = source_root / SCHEMA_SOURCE_DIRECTORY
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
        schemas[filename] = document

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
        schemas=schemas,
    )

    manifest = {
        "provider_http_contract_id": PROVIDER_HTTP_CONTRACT_ID,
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
    schemas: dict[str, dict[str, object]],
) -> list[dict[str, object]]:
    """Project only routes consumed by this provider from published OpenAPI."""

    source = source_root / OPENAPI_SOURCE
    if source.is_symlink() or not source.is_file():
        raise ValueError("upstream provider OpenAPI is not a regular file")
    raw_openapi = source.read_bytes()
    if not raw_openapi.endswith(b"\n") or raw_openapi.endswith(b"\n\n"):
        raise ValueError("upstream provider OpenAPI must end with one LF")
    openapi = parse_canonical_json_bytes(raw_openapi[:-1])
    if (
        type(openapi) is not dict
        or openapi.get("x-nmr-contract-id") != PROVIDER_HTTP_CONTRACT_ID
    ):
        raise ValueError("upstream provider OpenAPI identity has drifted")
    operations = _operations_by_name(openapi)
    output: list[dict[str, object]] = []
    for route_name in ROUTE_NAMES:
        document = _route_fact(
            route_name=route_name,
            operation=operations[route_name],
            schemas=schemas,
        )
        fact_path = Path(f"route_facts/{route_name}.v1.json")
        document = {
            **document,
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
                "source_path": OPENAPI_SOURCE.as_posix(),
            }
        )
    return output


def _operations_by_name(
    openapi: dict[str, object],
) -> dict[str, tuple[str, str, dict[str, object]]]:
    paths = openapi.get("paths")
    if type(paths) is not dict:
        raise ValueError("upstream provider OpenAPI paths have drifted")
    operations: dict[str, tuple[str, str, dict[str, object]]] = {}
    for raw_path, path_item in paths.items():
        if type(raw_path) is not str or type(path_item) is not dict:
            raise ValueError("upstream provider OpenAPI paths have drifted")
        for method, operation in path_item.items():
            if type(method) is not str or type(operation) is not dict:
                raise ValueError("upstream provider OpenAPI operation has drifted")
            name = operation.get("operationId")
            if name in ROUTE_NAMES:
                if name in operations:
                    raise ValueError(f"upstream {name} operation is duplicated")
                operations[name] = (method.upper(), raw_path, operation)
    if set(operations) != set(ROUTE_NAMES):
        raise ValueError("upstream provider operations have drifted")
    return operations


def _route_fact(
    *,
    route_name: str,
    operation: tuple[str, str, dict[str, object]],
    schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    method, raw_path, document = operation
    preferred_request_schema_id, request_content_type, request_schema_ids = (
        _request_facts(document)
    )
    response_schema_id = _required_text(document, "x-nmr-response-schema-id")
    maximum_query = _nonnegative_int(document, "x-nmr-max-query-bytes")
    maximum_response_body = _positive_int(document, "x-nmr-max-response-bytes")
    requires_content_digest = document.get("x-nmr-requires-content-digest")
    query_parameters = _query_parameters(document)
    response_content_type, response_cache_control = _success_response_facts(
        document,
        response_schema_id=response_schema_id,
    )
    schema_ids = {schema["$id"] for schema in schemas.values()}
    if (
        method not in {"GET", "POST", "PUT"}
        or not raw_path.startswith("/")
        or type(requires_content_digest) is not bool
        or requires_content_digest != (request_content_type is not None)
        or any(schema_id not in schema_ids for schema_id in request_schema_ids)
        or response_schema_id not in schema_ids
    ):
        raise ValueError(f"upstream {route_name} route policy has drifted")
    responses = document.get("responses")
    if type(responses) is not dict or "200" not in responses:
        raise ValueError(f"upstream {route_name} responses have drifted")
    try:
        problem_statuses = sorted(
            int(status) for status in responses if status != "200"
        )
    except (TypeError, ValueError):
        raise ValueError(f"upstream {route_name} responses have drifted") from None
    if any(status < 400 or status > 599 for status in problem_statuses):
        raise ValueError(f"upstream {route_name} responses have drifted")
    problem_types_by_status = {
        str(status): _problem_type(responses[str(status)])
        for status in problem_statuses
    }
    return {
        "max_query_bytes": maximum_query,
        "max_response_body_bytes": maximum_response_body,
        "method": method,
        "preferred_request_schema_id": preferred_request_schema_id,
        "problem_statuses": problem_statuses,
        "problem_types_by_status": problem_types_by_status,
        "query_parameters": query_parameters,
        "raw_path": raw_path,
        "request_content_type": request_content_type,
        "request_schema_ids": list(request_schema_ids),
        "requires_content_digest": requires_content_digest,
        "response_cache_control": response_cache_control,
        "response_content_type": response_content_type,
        "response_schema_id": response_schema_id,
        "route_name": route_name,
    }


def _problem_type(response: object) -> str:
    if type(response) is not dict:
        raise ValueError("upstream problem response has drifted")
    content = response.get("content")
    if type(content) is not dict or set(content) != {"application/problem+json"}:
        raise ValueError("upstream problem response has drifted")
    media = content["application/problem+json"]
    if type(media) is not dict or type(media.get("schema")) is not dict:
        raise ValueError("upstream problem response has drifted")
    schema = media["schema"]
    assert isinstance(schema, dict)
    properties = schema.get("properties")
    if type(properties) is not dict or type(properties.get("type")) is not dict:
        raise ValueError("upstream problem response has drifted")
    type_schema = properties["type"]
    assert isinstance(type_schema, dict)
    problem_type = type_schema.get("const")
    if type(problem_type) is not str or not problem_type:
        raise ValueError("upstream problem response has drifted")
    return problem_type


def _query_parameters(operation: dict[str, object]) -> list[dict[str, object]]:
    """Retain query spelling, requiredness, and schemas used in signed targets."""

    parameters = operation.get("parameters", [])
    if type(parameters) is not list:
        raise ValueError("upstream query parameter policy has drifted")
    projected: list[dict[str, object]] = []
    names: set[str] = set()
    for parameter in parameters:
        if type(parameter) is not dict:
            raise ValueError("upstream query parameter policy has drifted")
        if parameter.get("in") != "query":
            continue
        name = parameter.get("name")
        required = parameter.get("required")
        schema = parameter.get("schema")
        if (
            type(name) is not str
            or not name
            or type(required) is not bool
            or type(schema) is not dict
        ):
            raise ValueError("upstream query parameter policy has drifted")
        if name in names:
            raise ValueError("upstream query parameter policy has drifted")
        names.add(name)
        projected.append(
            {
                "name": name,
                "required": required,
                "schema": schema,
            }
        )
    return projected


def _request_facts(
    operation: dict[str, object],
) -> tuple[str | None, str | None, tuple[str, ...]]:
    """Validate one published request family and retain all admitted identities."""

    singular_field = "x-nmr-request-schema-id"
    plural_field = "x-nmr-request-schema-ids"
    preferred_field = "x-nmr-preferred-request-schema-id"
    has_singular = singular_field in operation
    has_plural = plural_field in operation
    has_preferred = preferred_field in operation

    if not has_singular and not has_plural and not has_preferred:
        if "requestBody" in operation:
            raise ValueError("bodyless upstream route declares requestBody")
        return None, None, ()

    if has_singular and not has_plural and not has_preferred:
        schema_id = _required_text(operation, singular_field)
        _require_request_body(operation, {"$ref": _component_ref(schema_id)})
        return schema_id, "application/json", (schema_id,)

    if not has_singular and has_plural and has_preferred:
        raw_schema_ids = operation.get(plural_field)
        if (
            type(raw_schema_ids) is not list
            or len(raw_schema_ids) < 2
            or any(
                type(schema_id) is not str or not schema_id
                for schema_id in raw_schema_ids
            )
            or len(set(raw_schema_ids)) != len(raw_schema_ids)
        ):
            raise ValueError(f"upstream OpenAPI {plural_field} has drifted")
        schema_ids = tuple(raw_schema_ids)
        preferred_schema_id = _required_text(operation, preferred_field)
        if preferred_schema_id not in schema_ids:
            raise ValueError(f"upstream OpenAPI {preferred_field} has drifted")
        _require_request_body(
            operation,
            {
                "discriminator": {
                    "mapping": {
                        schema_id: _component_ref(schema_id)
                        for schema_id in schema_ids
                    },
                    "propertyName": "schema_id",
                },
                "oneOf": [
                    {"$ref": _component_ref(schema_id)} for schema_id in schema_ids
                ],
            },
        )
        return preferred_schema_id, "application/json", schema_ids

    raise ValueError("upstream request schema extensions have drifted")


def _require_request_body(
    operation: dict[str, object], schema: dict[str, object]
) -> None:
    request_body = operation.get("requestBody")
    expected = {
        "content": {"application/json": {"schema": schema}},
        "required": True,
    }
    if (
        type(request_body) is not dict
        or request_body.get("required") is not True
        or request_body != expected
    ):
        raise ValueError("upstream request body policy has drifted")


def _component_ref(schema_id: str) -> str:
    return f"#/components/schemas/{schema_id}"


def _success_response_facts(
    operation: dict[str, object],
    *,
    response_schema_id: str,
) -> tuple[str, str]:
    responses = operation.get("responses")
    if type(responses) is not dict or type(responses.get("200")) is not dict:
        raise ValueError("upstream success response has drifted")
    success = responses["200"]
    assert isinstance(success, dict)
    _require_schema_ref(
        success.get("content"),
        "application/json",
        response_schema_id,
    )
    headers = success.get("headers")
    if type(headers) is not dict or type(headers.get("Cache-Control")) is not dict:
        raise ValueError("upstream response cache policy has drifted")
    cache_header = headers["Cache-Control"]
    assert isinstance(cache_header, dict)
    if cache_header.get("schema") != {"const": "no-store"}:
        raise ValueError("upstream response cache policy has drifted")
    return "application/json", "no-store"


def _require_schema_ref(content: object, media_type: str, schema_id: str) -> None:
    expected = {media_type: {"schema": {"$ref": f"#/components/schemas/{schema_id}"}}}
    if content != expected:
        raise ValueError("upstream OpenAPI schema binding has drifted")


def _required_text(document: dict[str, object], field: str) -> str:
    value = document.get(field)
    if type(value) is not str or not value:
        raise ValueError(f"upstream OpenAPI {field} has drifted")
    return value


def _nonnegative_int(document: dict[str, object], field: str) -> int:
    value = document.get(field)
    if type(value) is not int or value < 0:
        raise ValueError(f"upstream OpenAPI {field} has drifted")
    return value


def _positive_int(document: dict[str, object], field: str) -> int:
    value = _nonnegative_int(document, field)
    if value == 0:
        raise ValueError(f"upstream OpenAPI {field} has drifted")
    return value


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
