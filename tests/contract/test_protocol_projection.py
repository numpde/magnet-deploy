from __future__ import annotations

from hashlib import sha256
from pathlib import Path, PurePosixPath
import stat
import unittest

from magnet_provider.attempt_start import MAX_ATTEMPT_START_BODY_BYTES
from magnet_provider.attempt_outcome import (
    MAX_ATTEMPT_COMPLETE_BODY_BYTES,
    MAX_ATTEMPT_FAIL_BODY_BYTES,
)
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider.job_input import JOB_INPUT_READ_RESPONSE_SCHEMA_ID
from magnet_provider import provider_http


PROJECTION_ROOT = Path("/contracts/upstream/nmr_api_v1")
EXPECTED_SCHEMAS = {
    "execution_attempt_complete_command_request.v1.schema.json": (
        838,
        "09af9b073c37ae9a18c7843174aadc6e853ec3046c25ff7577fe4fd697ae8c25",
    ),
    "execution_attempt_complete_response.v1.schema.json": (
        1001,
        "161823f4869d8879e4af8f595935247b38b04a5c34ebf76e1c2576b0eea19309",
    ),
    "execution_attempt_fail_command_request.v1.schema.json": (
        822,
        "5ac0366f3c44a5470b632b1c33fdb16cf07bfeee541fa8ce8251235220750abb",
    ),
    "execution_attempt_fail_response.v1.schema.json": (
        918,
        "3796a547d19bd163f63187d11fc4363b4ff3445f4023a367f0a95d9ec44b022c",
    ),
    "execution_attempt_start_request.v1.schema.json": (
        551,
        "8d4bca3d4f6006fc067e4c37f4bd55ec980b16593c1ea33af808cbaf64750cd3",
    ),
    "execution_attempt_start_response.v1.schema.json": (
        954,
        "34c4bd925e328d4276c00cc7b0827cdc64261650160218a433b0059cdca1034d",
    ),
    "job_input_read_response.v1.schema.json": (
        925,
        "e2e1b3622e892696bbd04085561559db6c4b2ed1e7008eeb80224c645dccf0fa",
    ),
    "jobs_list_response.v1.schema.json": (
        1480,
        "18dcc76b1dcdc2a1cf8df82332ddaca2ae8adf38f8c7e27f0968d03356b344c3",
    ),
}
ROUTE_NAMES = (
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
        self.assertEqual(len(entries), 8)
        self.assertEqual(
            [entry["source_path"] for entry in entries],
            sorted(entry["source_path"] for entry in entries),
        )
        self.assertEqual(
            {path.name for path in (PROJECTION_ROOT / "schemas").iterdir()},
            set(EXPECTED_SCHEMAS),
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
            self.assertIn(local_path.name, EXPECTED_SCHEMAS)
            expected_length, expected_digest = EXPECTED_SCHEMAS[local_path.name]
            self.assertEqual(entry["byte_length"], expected_length)
            self.assertEqual(entry["sha256"], "sha256:" + expected_digest)
            self.assertEqual(
                entry["source_path"],
                "nmr_api/provider/schemas/" + local_path.name,
            )

            raw_schema = (PROJECTION_ROOT / local_path).read_bytes()
            self.assertEqual(
                stat.S_IMODE((PROJECTION_ROOT / local_path).stat().st_mode),
                0o644,
            )
            self.assertEqual(len(raw_schema), expected_length)
            self.assertEqual(sha256(raw_schema).hexdigest(), expected_digest)
            self.assertTrue(raw_schema.endswith(b"\n"))
            schema = parse_canonical_json_bytes(raw_schema[:-1])
            self.assertIs(type(schema), dict)
            self.assertEqual(schema["$id"], entry["schema_id"])
            self.assertEqual(
                schema["$schema"],
                "https://json-schema.org/draft/2020-12/schema",
            )
            schema_ids.add(entry["schema_id"])
        self.assertEqual(len(schema_ids), 8)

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
            {name: document["raw_path"] for name, document in documents.items()},
            runtime_paths,
        )
        for name, document in documents.items():
            is_read = name == "job_input_read"
            self.assertEqual(document["method"], "GET" if is_read else "POST")
            self.assertEqual(
                document["request_content_type"],
                None if is_read else provider_http._JSON_CONTENT_TYPE,
            )
            self.assertEqual(document["requires_content_digest"], not is_read)
            self.assertEqual(
                document["response_content_type"],
                provider_http._JSON_CONTENT_TYPE,
            )
        job_input = documents["job_input_read"]
        self.assertEqual(
            job_input["max_query_bytes"],
            provider_http._MAX_JOB_INPUT_QUERY_BYTES,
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
        self.assertFalse(schema["additionalProperties"])


if __name__ == "__main__":
    unittest.main()
