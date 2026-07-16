from __future__ import annotations

from hashlib import sha256
from pathlib import Path, PurePosixPath
import stat
import unittest

from magnet_provider.attempt_start import (
    ATTEMPT_START_REQUEST_SCHEMA_ID,
    ATTEMPT_START_RESPONSE_SCHEMA_ID,
    MAX_ATTEMPT_START_BODY_BYTES,
)
from magnet_provider.attempt_outcome import (
    ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID,
    ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID,
    ATTEMPT_FAIL_REQUEST_SCHEMA_ID,
    ATTEMPT_FAIL_RESPONSE_SCHEMA_ID,
    MAX_ATTEMPT_COMPLETE_BODY_BYTES,
    MAX_ATTEMPT_FAIL_BODY_BYTES,
)
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.job_feed import (
    JOBS_LIST_RESPONSE_SCHEMA_ID,
    MAX_JOB_FEED_QUERY_BYTES,
)
from magnet_provider.job_input import JOB_INPUT_READ_RESPONSE_SCHEMA_ID
from magnet_provider import provider_http


PROJECTION_ROOT = Path("/contracts/upstream/nmr_api_v1")
PROJECTED_SCHEMA_IDS = {
    "execution_attempt_complete_command_request.v1.schema.json": (
        ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID
    ),
    "execution_attempt_complete_response.v1.schema.json": (
        ATTEMPT_COMPLETE_RESPONSE_SCHEMA_ID
    ),
    "execution_attempt_fail_command_request.v1.schema.json": (
        ATTEMPT_FAIL_REQUEST_SCHEMA_ID
    ),
    "execution_attempt_fail_response.v1.schema.json": (
        ATTEMPT_FAIL_RESPONSE_SCHEMA_ID
    ),
    "execution_attempt_start_request.v1.schema.json": (
        ATTEMPT_START_REQUEST_SCHEMA_ID
    ),
    "execution_attempt_start_response.v1.schema.json": (
        ATTEMPT_START_RESPONSE_SCHEMA_ID
    ),
    "job_input_read_response.v1.schema.json": JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
    "jobs_list_response.v1.schema.json": JOBS_LIST_RESPONSE_SCHEMA_ID,
}
ROUTE_NAMES = (
    "jobs_list",
    "job_input_read",
    "execution_attempt_start",
    "execution_attempt_complete",
    "execution_attempt_fail",
)


class ProtocolProjectionTests(unittest.TestCase):
    def test_manifest_and_schema_closure_are_exact(self) -> None:
        self.assertEqual(
            {path.name for path in PROJECTION_ROOT.iterdir()},
            {"manifest.json", "route_facts", "schemas"},
        )
        raw_manifest = (PROJECTION_ROOT / "manifest.json").read_bytes()
        self.assertEqual(
            stat.S_IMODE((PROJECTION_ROOT / "manifest.json").stat().st_mode),
            0o644,
        )
        self.assertTrue(raw_manifest.endswith(b"\n"))
        manifest = parse_canonical_json_bytes(raw_manifest[:-1])
        self.assertIs(type(manifest), dict)
        self.assertEqual(
            set(manifest),
            {"route_facts", "schema_id", "schemas", "source_revision"},
        )
        self.assertEqual(manifest["schema_id"], "magnet.upstream.nmr_api_v1.v1")
        self.assertEqual(
            manifest["source_revision"],
            "22affd6b0887ec4148791848c4d53421b5b0343a",
        )

        entries = manifest["schemas"]
        self.assertIs(type(entries), list)
        self.assertEqual(len(entries), len(PROJECTED_SCHEMA_IDS))
        self.assertEqual(
            [entry["source_path"] for entry in entries],
            sorted(entry["source_path"] for entry in entries),
        )
        self.assertEqual(
            {path.name for path in (PROJECTION_ROOT / "schemas").iterdir()},
            set(PROJECTED_SCHEMA_IDS),
        )

        schema_ids: set[str] = set()
        for entry in entries:
            self.assertIs(type(entry), dict)
            self.assertEqual(
                set(entry),
                {"byte_length", "local_path", "schema_id", "sha256", "source_path"},
            )
            local_path = PurePosixPath(entry["local_path"])
            self.assertEqual(local_path.parts, ("schemas", local_path.name))
            self.assertIn(local_path.name, PROJECTED_SCHEMA_IDS)
            self.assertEqual(
                entry["source_path"],
                "nmr_api/provider/schemas/" + local_path.name,
            )

            raw_schema = (PROJECTION_ROOT / local_path).read_bytes()
            self.assertEqual(
                stat.S_IMODE((PROJECTION_ROOT / local_path).stat().st_mode),
                0o644,
            )
            self.assertEqual(entry["byte_length"], len(raw_schema))
            self.assertEqual(
                entry["sha256"],
                "sha256:" + sha256(raw_schema).hexdigest(),
            )
            self.assertTrue(raw_schema.endswith(b"\n"))
            schema = parse_canonical_json_bytes(raw_schema[:-1])
            self.assertIs(type(schema), dict)
            self.assertEqual(schema["$id"], entry["schema_id"])
            self.assertEqual(
                schema["$id"],
                PROJECTED_SCHEMA_IDS[local_path.name],
            )
            self.assertEqual(
                schema["$schema"],
                "https://json-schema.org/draft/2020-12/schema",
            )
            schema_ids.add(entry["schema_id"])
        self.assertEqual(len(schema_ids), len(PROJECTED_SCHEMA_IDS))

        route_facts = manifest["route_facts"]
        self.assertEqual(
            [route_fact["route_name"] for route_fact in route_facts],
            list(ROUTE_NAMES),
        )
        route_directory = PROJECTION_ROOT / "route_facts"
        self.assertEqual(
            {path.name for path in route_directory.iterdir()},
            {f"{route_name}.v1.json" for route_name in ROUTE_NAMES},
        )
        documents: dict[str, dict[str, object]] = {}
        for route_fact in route_facts:
            self.assertEqual(
                set(route_fact),
                {
                    "byte_length",
                    "local_path",
                    "route_name",
                    "sha256",
                    "source_path",
                },
            )
            route_name = route_fact["route_name"]
            self.assertIn(route_name, ROUTE_NAMES)
            self.assertEqual(
                route_fact["source_path"],
                "nmr_api/provider/routes.py",
            )
            filename = f"{route_name}.v1.json"
            local_path = PurePosixPath(route_fact["local_path"])
            self.assertEqual(local_path.parts, ("route_facts", filename))
            path = PROJECTION_ROOT / local_path
            raw = path.read_bytes()
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            self.assertEqual(route_fact["byte_length"], len(raw))
            self.assertEqual(
                route_fact["sha256"],
                "sha256:" + sha256(raw).hexdigest(),
            )
            self.assertTrue(raw.endswith(b"\n"))
            document = parse_canonical_json_bytes(raw[:-1])
            self.assertIs(type(document), dict)
            self.assertEqual(
                set(document),
                {
                    "max_body_bytes",
                    "max_query_bytes",
                    "method",
                    "raw_path",
                    "request_content_type",
                    "requires_content_digest",
                    "response_content_type",
                    "route_name",
                    "schema_id",
                },
            )
            self.assertIs(type(document["max_body_bytes"]), int)
            self.assertIs(type(document["max_query_bytes"]), int)
            self.assertIs(type(document["requires_content_digest"]), bool)
            self.assertEqual(document["route_name"], route_name)
            self.assertEqual(
                document["schema_id"],
                f"magnet.upstream.nmr_api_v1.{route_name}_route.v1",
            )
            documents[route_name] = document

        self.assertEqual(
            documents["execution_attempt_start"]["max_body_bytes"],
            MAX_ATTEMPT_START_BODY_BYTES,
        )
        self.assertEqual(
            documents["execution_attempt_complete"]["max_body_bytes"],
            MAX_ATTEMPT_COMPLETE_BODY_BYTES,
        )
        self.assertEqual(
            documents["execution_attempt_fail"]["max_body_bytes"],
            MAX_ATTEMPT_FAIL_BODY_BYTES,
        )
        runtime_paths = {
            "job_input_read": provider_http._JOB_INPUT_PATH,
            "execution_attempt_start": provider_http._ATTEMPT_START_PATH,
            "execution_attempt_complete": provider_http._ATTEMPT_COMPLETE_PATH,
            "execution_attempt_fail": provider_http._ATTEMPT_FAIL_PATH,
        }
        self.assertEqual(
            {
                name: documents[name]["raw_path"]
                for name in runtime_paths
            },
            runtime_paths,
        )
        for name, document in documents.items():
            is_read = name in {"jobs_list", "job_input_read"}
            self.assertEqual(document["method"], "GET" if is_read else "POST")
            self.assertEqual(
                document["request_content_type"],
                None if is_read else provider_http._JSON_CONTENT_TYPE,
            )
            self.assertIs(document["requires_content_digest"], not is_read)
            self.assertEqual(
                document["response_content_type"],
                provider_http._JSON_CONTENT_TYPE,
            )
        job_input = documents["job_input_read"]
        self.assertEqual(
            job_input["max_query_bytes"],
            provider_http._MAX_JOB_INPUT_QUERY_BYTES,
        )
        jobs_list = documents["jobs_list"]
        self.assertEqual(jobs_list["raw_path"], "/provider/v1/jobs")
        self.assertEqual(
            jobs_list["max_query_bytes"],
            MAX_JOB_FEED_QUERY_BYTES,
        )

    def test_input_read_runtime_boundary_matches_projected_schema(self) -> None:
        raw = (
            PROJECTION_ROOT / "schemas/job_input_read_response.v1.schema.json"
        ).read_bytes()
        schema = parse_canonical_json_bytes(raw[:-1])
        self.assertEqual(schema["$id"], JOB_INPUT_READ_RESPONSE_SCHEMA_ID)
        self.assertEqual(
            set(schema["required"]),
            {
                "canonical_input_base64",
                "input_byte_length",
                "input_fingerprint",
                "input_schema_id",
                "job_ref",
                "schema_id",
            },
        )
        self.assertIs(schema["additionalProperties"], False)

    def test_job_feed_runtime_boundary_matches_projected_schema(self) -> None:
        raw = (
            PROJECTION_ROOT / "schemas/jobs_list_response.v1.schema.json"
        ).read_bytes()
        schema = parse_canonical_json_bytes(raw[:-1])
        self.assertEqual(schema["$id"], JOBS_LIST_RESPONSE_SCHEMA_ID)
        self.assertEqual(
            set(schema["required"]),
            {"analysis_kind_ref", "jobs", "next_cursor", "schema_id"},
        )
        self.assertEqual(
            set(schema["properties"]["jobs"]["items"]["required"]),
            {
                "analysis_kind_ref",
                "created_at",
                "input_byte_length",
                "input_fingerprint",
                "input_schema_id",
                "job_ref",
            },
        )
        self.assertIs(schema["additionalProperties"], False)
        self.assertIs(
            schema["properties"]["jobs"]["items"]["additionalProperties"],
            False,
        )


if __name__ == "__main__":
    unittest.main()
