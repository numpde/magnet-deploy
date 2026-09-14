from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path, PurePosixPath
import stat
import unittest

from magnet_provider.attempt_start import (
    ATTEMPT_START_REQUEST_SCHEMA_ID,
    MAX_ATTEMPT_START_RESPONSE_BYTES,
)
from magnet_provider.attempt_read import (
    MAX_ATTEMPT_READ_RESPONSE_BYTES,
)
from magnet_provider.attempt_progress import (
    MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES,
)
from magnet_provider.attempt_outcome import (
    MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES,
    MAX_ATTEMPT_FAIL_RESPONSE_BYTES,
    MAX_CANONICAL_RESULT_BYTES,
    MAX_FAILURE_CODE_CHARS,
    MAX_FAILURE_MESSAGE_CHARS,
    MAX_RESULT_SCHEMA_ID_CHARS,
)
from magnet_provider.analysis_kind_ref import MAX_ANALYSIS_KIND_REF_CHARS
from magnet_provider.canonical_json import parse_canonical_json_bytes
from magnet_provider import execution_attempt_inventory as inventory_contract
from magnet_provider.job_feed import (
    JOBS_LIST_RESPONSE_SCHEMA_ID,
    MAX_JOB_FEED_RESPONSE_BYTES,
)
from magnet_provider.job_input import (
    JOB_INPUT_READ_RESPONSE_SCHEMA_ID,
    JOB_INPUT_SCHEMA_ID,
    MAX_JOB_SPECIFICATION_BYTES,
    MAX_JOB_INPUT_READ_RESPONSE_BYTES,
)
from magnet_provider import provider_hello as provider_hello_contract
from magnet_provider import provider_http
from magnet_provider import _nmr_api_failure_contract as failure_contract
from magnet_provider import protocol_values
from magnet_provider import signing_identity
from magnet_provider import startup_documents
from magnet_provider import analysis_kind_ref as analysis_kind_contract
from magnet_provider import attempt_identity as attempt_identity_contract
from magnet_provider import attempt_outcome as attempt_outcome_contract
from magnet_provider import attempt_progress as attempt_progress_contract
from magnet_provider import attempt_read as attempt_read_contract
from magnet_provider import attempt_start as attempt_start_contract
from magnet_provider import job_feed as job_feed_contract
from magnet_provider import job_input as job_input_contract
from magnet_provider import resource_ref as resource_ref_contract
from magnet_provider.resource_ref import MAX_JOB_REF_CHARS


PROJECTION_ROOT = Path("/contracts/upstream/nmr_api_v1")
REVIEWED_MAKEFILE = Path("/reviewed-root/Makefile")
_SERVER_PROBLEM_TYPES = {
    500: "urn:nmr-api:problem:internal-error",
    503: "urn:nmr-api:problem:service-unavailable",
}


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
            {
                "provider_http_contract_id",
                "route_facts",
                "schema_id",
                "schemas",
                "source_revision",
            },
        )
        self.assertEqual(manifest["schema_id"], "magnet.upstream.nmr_api_v1.v1")
        pin_prefix = "override NMR_API_V1_REVISION := "
        pins = [
            line.removeprefix(pin_prefix)
            for line in REVIEWED_MAKEFILE.read_text(encoding="utf-8").splitlines()
            if line.startswith(pin_prefix)
        ]
        self.assertEqual(len(pins), 1)
        self.assertRegex(pins[0], r"^[0-9a-f]{40}$")
        self.assertEqual(manifest["source_revision"], pins[0])

        entries = manifest["schemas"]
        self.assertIs(type(entries), list)
        self.assertEqual(
            [entry["source_path"] for entry in entries],
            sorted(entry["source_path"] for entry in entries),
        )
        self.assertEqual(
            {path.name for path in (PROJECTION_ROOT / "schemas").iterdir()},
            {
                PurePosixPath(entry["local_path"]).name
                for entry in entries
            },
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
                schema["$schema"],
                "https://json-schema.org/draft/2020-12/schema",
            )
            schema_ids.add(entry["schema_id"])
        self.assertEqual(len(schema_ids), len(entries))

        route_facts = manifest["route_facts"]
        self.assertIs(type(route_facts), list)
        route_directory = PROJECTION_ROOT / "route_facts"
        self.assertEqual(
            {path.name for path in route_directory.iterdir()},
            {
                PurePosixPath(route_fact["local_path"]).name
                for route_fact in route_facts
            },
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
            self.assertEqual(
                route_fact["source_path"],
                "nmr_api/provider/openapi/openapi.v1.json",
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
                    "max_query_bytes",
                    "max_response_body_bytes",
                    "method",
                    "preferred_request_schema_id",
                    "problem_statuses",
                    "problem_types_by_status",
                    "query_parameters",
                    "raw_path",
                    "request_content_type",
                    "request_schema_ids",
                    "requires_content_digest",
                    "response_cache_control",
                    "response_content_type",
                    "response_schema_id",
                    "route_name",
                    "schema_id",
                },
            )
            self.assertIs(type(document["max_query_bytes"]), int)
            self.assertIs(type(document["max_response_body_bytes"]), int)
            self.assertIs(type(document["problem_statuses"]), list)
            self.assertIs(type(document["problem_types_by_status"]), dict)
            self.assertEqual(
                set(document["problem_types_by_status"]),
                {str(status) for status in document["problem_statuses"]},
            )
            self.assertIs(type(document["request_schema_ids"]), list)
            if document["request_content_type"] is None:
                self.assertEqual(document["request_schema_ids"], [])
                self.assertIsNone(document["preferred_request_schema_id"])
            else:
                self.assertIn(
                    document["preferred_request_schema_id"],
                    document["request_schema_ids"],
                )
            self.assertIs(type(document["requires_content_digest"]), bool)
            self.assertEqual(document["response_cache_control"], "no-store")
            self.assertEqual(document["route_name"], route_name)
            self.assertEqual(
                document["schema_id"],
                f"magnet.upstream.nmr_api_v1.{route_name}_route.v1",
            )
            documents[route_name] = document

        self.assertEqual(
            {
                name: (
                    document["method"],
                    document["raw_path"],
                )
                for name, document in documents.items()
            },
            {
                "jobs_list": ("GET", provider_http._JOB_FEED_PATH),
                "job_input_read": ("GET", provider_http._JOB_INPUT_PATH),
                "provider_hello": ("POST", provider_http._PROVIDER_HELLO_PATH),
                "execution_attempt_start": (
                    "POST", provider_http._ATTEMPT_START_PATH
                ),
                "execution_attempts_list": (
                    "GET", provider_http._ATTEMPT_INVENTORY_PATH
                ),
                "execution_attempt_read": ("GET", provider_http._ATTEMPT_READ_PATH),
                "execution_attempt_progress": (
                    "PUT", provider_http._ATTEMPT_PROGRESS_PATH
                ),
                "execution_attempt_complete": (
                    "POST", provider_http._ATTEMPT_COMPLETE_PATH
                ),
                "execution_attempt_fail": ("POST", provider_http._ATTEMPT_FAIL_PATH),
            },
        )
        self.assertEqual(
            {
                name: document["max_response_body_bytes"]
                for name, document in documents.items()
            },
            {
                "jobs_list": MAX_JOB_FEED_RESPONSE_BYTES,
                "job_input_read": MAX_JOB_INPUT_READ_RESPONSE_BYTES,
                "provider_hello": (
                    provider_hello_contract.MAX_PROVIDER_HELLO_RESPONSE_BYTES
                ),
                "execution_attempt_start": MAX_ATTEMPT_START_RESPONSE_BYTES,
                "execution_attempts_list": (
                    inventory_contract.MAX_EXECUTION_ATTEMPT_INVENTORY_RESPONSE_BYTES
                ),
                "execution_attempt_read": MAX_ATTEMPT_READ_RESPONSE_BYTES,
                "execution_attempt_progress": MAX_ATTEMPT_PROGRESS_RESPONSE_BYTES,
                "execution_attempt_complete": MAX_ATTEMPT_COMPLETE_RESPONSE_BYTES,
                "execution_attempt_fail": MAX_ATTEMPT_FAIL_RESPONSE_BYTES,
            },
        )
        for document in documents.values():
            self.assertEqual(
                document["response_content_type"],
                provider_http._JSON_CONTENT_TYPE,
            )
            problem_types = document["problem_types_by_status"]
            # Traefik can synthesize 502/504 without an API problem document.
            # Every API-owned server problem must still enter the same runtime
            # availability channel; that channel may contain edge-only statuses.
            server_statuses = {
                status
                for status in document["problem_statuses"]
                if status >= 500
            }
            self.assertTrue(
                server_statuses.issubset(provider_http._UNAVAILABLE_RESPONSE_STATUSES)
            )
            for status in server_statuses:
                self.assertEqual(
                    problem_types[str(status)],
                    _SERVER_PROBLEM_TYPES[status],
                )
            client_statuses = {
                status
                for status in document["problem_statuses"]
                if status < 500
            }
            # Historical route compatibility is checked against the current
            # authoritative operation projection, not a second local parser.
            current = failure_contract.OPERATIONS[document["route_name"]]
            self.assertTrue(client_statuses.issubset(current))
            for status in client_statuses:
                self.assertIn(
                    problem_types[str(status)],
                    {failure_contract.PROFILES[index]["properties"]["type"]["const"]
                     for index in current[status]},
                )

    def test_input_read_runtime_boundary_matches_projected_schema(self) -> None:
        raw = (
            PROJECTION_ROOT / "schemas/job_input_read_response.v1.schema.json"
        ).read_bytes()
        schema = parse_canonical_json_bytes(raw[:-1])
        self.assertEqual(schema["$id"], JOB_INPUT_READ_RESPONSE_SCHEMA_ID)
        self.assertEqual(
            schema["properties"]["input_schema_id"]["const"],
            JOB_INPUT_SCHEMA_ID,
        )
        self.assertEqual(
            schema["properties"]["input_byte_length"]["maximum"],
            MAX_JOB_SPECIFICATION_BYTES,
        )
        self.assertEqual(
            schema["properties"]["canonical_input_base64"]["maxLength"],
            4 * ((MAX_JOB_SPECIFICATION_BYTES + 2) // 3),
        )

    def test_attempt_payload_limits_match_projected_schemas(self) -> None:
        start = _projected_schema(
            "execution_attempt_start_request.v1.schema.json"
        )
        minimum_job_ref = "job:a"
        command = attempt_start_contract.prepare_attempt_start(
            job_ref=minimum_job_ref,
            provider_ref="provider:a",
            provider_attempt_key="magnet-provider.v1:a",
        )
        emitted_start = parse_canonical_json_bytes(command.canonical_body)
        self.assertEqual(
            set(start),
            {
                "$id",
                "$schema",
                "additionalProperties",
                "description",
                "properties",
                "required",
                "type",
            },
        )
        self.assertEqual(start["type"], "object")
        start_fields = {
            "schema_id",
            "job_ref",
            "provider_attempt_key",
        }
        self.assertEqual(set(start["properties"]), start_fields)
        self.assertEqual(set(start["required"]), start_fields)
        self.assertEqual(set(emitted_start), set(start["properties"]))
        self.assertEqual(set(emitted_start), set(start["required"]))
        self.assertIs(start["additionalProperties"], False)
        self.assertEqual(set(start["properties"]["schema_id"]), {"const"})
        self.assertEqual(
            set(start["properties"]["job_ref"]),
            {"maxLength", "minLength", "pattern", "type"},
        )
        self.assertEqual(
            set(start["properties"]["provider_attempt_key"]),
            {"description", "maxLength", "pattern", "type"},
        )
        self.assertEqual(
            start["properties"]["schema_id"]["const"],
            ATTEMPT_START_REQUEST_SCHEMA_ID,
        )
        self.assertEqual(
            emitted_start["schema_id"],
            start["properties"]["schema_id"]["const"],
        )
        self.assertIs(type(emitted_start["schema_id"]), str)
        self.assertIs(type(start["properties"]["schema_id"]["const"]), str)
        self.assertNotIn("provider_ref", start["properties"])
        self.assertEqual(start["properties"]["job_ref"]["type"], "string")
        self.assertIs(type(emitted_start["job_ref"]), str)
        self.assertEqual(
            start["properties"]["provider_attempt_key"]["type"],
            "string",
        )
        self.assertIs(type(emitted_start["provider_attempt_key"]), str)
        self.assertEqual(
            start["properties"]["job_ref"]["minLength"],
            len(minimum_job_ref),
        )
        self.assertTrue(resource_ref_contract.is_job_ref(minimum_job_ref))
        self.assertFalse(resource_ref_contract.is_job_ref("job:"))
        self.assertEqual(
            start["properties"]["job_ref"]["maxLength"],
            MAX_JOB_REF_CHARS,
        )
        self.assertEqual(
            start["properties"]["job_ref"]["pattern"],
            f"^{resource_ref_contract._JOB_REF.pattern}(?![\\s\\S])",
        )
        self.assertEqual(
            start["properties"]["provider_attempt_key"]["pattern"],
            (
                f"^{attempt_identity_contract._PROVIDER_ATTEMPT_KEY.pattern}"
                r"(?![\s\S])"
            ),
        )
        provider_attempt_key_max_length = start["properties"][
            "provider_attempt_key"
        ]["maxLength"]
        self.assertIs(type(provider_attempt_key_max_length), int)
        provider_attempt_key_min_length = start["properties"][
            "provider_attempt_key"
        ].get("minLength", 1)
        self.assertIs(type(provider_attempt_key_min_length), int)
        self.assertEqual(provider_attempt_key_min_length, 1)
        self.assertTrue(
            attempt_identity_contract.is_bounded_provider_attempt_key(
                "a" * provider_attempt_key_max_length
            )
        )
        self.assertFalse(
            attempt_identity_contract.is_bounded_provider_attempt_key(
                "a" * (provider_attempt_key_max_length + 1)
            )
        )
        self.assertTrue(
            attempt_identity_contract.is_bounded_provider_attempt_key("a")
        )
        self.assertFalse(
            attempt_identity_contract.is_bounded_provider_attempt_key("")
        )
        progress_request = _projected_schema(
            "execution_attempt_progress_request.v1.schema.json"
        )
        self.assertEqual(
            progress_request["properties"]["phase"]["enum"],
            [
                phase.value
                for phase in attempt_progress_contract.AttemptProgressPhase
            ],
        )
        progress_response = _projected_schema(
            "execution_attempt_progress_response.v1.schema.json"
        )
        self.assertIn("condition_code", progress_request["required"])
        self.assertIn("condition_code", progress_response["required"])
        condition_code_semantics = (
            "string",
            attempt_progress_contract._MAX_CONDITION_CODE_CHARACTERS,
            (
                f"^{attempt_progress_contract._CONDITION_CODE.pattern}"
                r"(?![\s\S])"
            ),
        )
        for condition_code in (
            progress_request["properties"]["condition_code"],
            progress_response["properties"]["condition_code"],
        ):
            self.assertEqual(set(condition_code), {"description", "oneOf"})
            self.assertIs(type(condition_code["description"]), str)
            self.assertEqual(len(condition_code["oneOf"]), 2)
            string_variant, null_variant = condition_code["oneOf"]
            self.assertEqual(
                set(string_variant),
                {"description", "maxLength", "pattern", "type"},
            )
            self.assertIs(type(string_variant["description"]), str)
            self.assertEqual(set(null_variant), {"type"})
            self.assertEqual(
                (string_variant["type"], null_variant["type"]),
                ("string", "null"),
            )
            self.assertEqual(
                (
                    string_variant["type"],
                    string_variant["maxLength"],
                    string_variant["pattern"],
                ),
                condition_code_semantics,
            )
        complete = _projected_schema(
            "execution_attempt_complete_request.v1.schema.json"
        )
        self.assertEqual(
            complete["properties"]["canonical_result_base64"]["maxLength"],
            4 * MAX_CANONICAL_RESULT_BYTES // 3,
        )
        self.assertEqual(
            complete["properties"]["result_schema_id"]["maxLength"],
            MAX_RESULT_SCHEMA_ID_CHARS,
        )
        self.assertEqual(
            complete["properties"]["result_schema_id"]["not"],
            {"pattern": "[\\u0000\\ud800-\\udfff]"},
        )
        complete_response = _projected_schema(
            "execution_attempt_complete_response.v1.schema.json"
        )
        self.assertEqual(
            complete_response["properties"]["result_schema_id"],
            complete["properties"]["result_schema_id"],
        )
        fail = _projected_schema(
            "execution_attempt_fail_request.v1.schema.json"
        )
        self.assertEqual(
            fail["properties"]["failure_code"]["maxLength"],
            MAX_FAILURE_CODE_CHARS,
        )
        self.assertEqual(
            fail["properties"]["failure_code"]["pattern"],
            f"^{attempt_outcome_contract._FAILURE_CODE.pattern}(?![\\s\\S])",
        )
        self.assertEqual(
            fail["properties"]["failure_message"]["maxLength"],
            MAX_FAILURE_MESSAGE_CHARS,
        )
        jobs = _projected_schema("jobs_list_response.v1.schema.json")
        self.assertEqual(
            jobs["properties"]["analysis_kind_ref"]["maxLength"],
            MAX_ANALYSIS_KIND_REF_CHARS,
        )
        self.assertEqual(
            jobs["properties"]["analysis_kind_ref"]["pattern"],
            (
                f"^{analysis_kind_contract._ANALYSIS_KIND_REF.pattern}"
                r"(?![\s\S])"
            ),
        )

    def test_shared_wire_scalars_match_projected_schemas(self) -> None:
        timestamp_pattern = (
            f"^{protocol_values._API_UTC_TIMESTAMP.pattern}(?![\\s\\S])"
        )
        fingerprint_pattern = (
            f"^{protocol_values._SHA256_FINGERPRINT.pattern}(?![\\s\\S])"
        )
        start = _projected_schema(
            "execution_attempt_start_response.v1.schema.json"
        )
        progress = _projected_schema(
            "execution_attempt_progress_response.v1.schema.json"
        )
        complete = _projected_schema(
            "execution_attempt_complete_response.v1.schema.json"
        )
        fail = _projected_schema(
            "execution_attempt_fail_response.v1.schema.json"
        )
        jobs = _projected_schema("jobs_list_response.v1.schema.json")
        job_properties = jobs["properties"]["jobs"]["items"]["properties"]
        input_read = _projected_schema(
            "job_input_read_response.v1.schema.json"
        )
        self.assertEqual(
            {
                start["properties"]["started_at"]["pattern"],
                progress["properties"]["updated_at"]["pattern"],
                complete["properties"]["committed_at"]["pattern"],
                fail["properties"]["committed_at"]["pattern"],
                job_properties["created_at"]["pattern"],
            },
            {timestamp_pattern},
        )
        self.assertEqual(
            {
                complete["properties"]["result_fingerprint"]["pattern"],
                input_read["properties"]["input_fingerprint"]["pattern"],
                job_properties["input_fingerprint"]["pattern"],
            },
            {fingerprint_pattern},
        )
        self.assertEqual(
            protocol_values.parse_api_utc_timestamp(
                "2026-07-21T12:34:56.000001Z"
            ),
            datetime(2026, 7, 21, 12, 34, 56, 1, tzinfo=UTC),
        )
        for invalid in (
            None,
            "0000-01-01T00:00:00Z",
            "2026-02-30T00:00:00Z",
            "2026-07-21T12:34:56.000000Z",
            "2026-07-21T12:34:56.1Z",
            "2026-07-21T12:34:56+00:00",
        ):
            self.assertIsNone(protocol_values.parse_api_utc_timestamp(invalid))
        self.assertTrue(
            protocol_values.is_sha256_fingerprint("sha256:" + "a" * 64)
        )
        for invalid in (None, "sha256:" + "A" * 64, "sha256:" + "a" * 63):
            self.assertFalse(protocol_values.is_sha256_fingerprint(invalid))

        expected_attempt_states = protocol_values._EXECUTION_ATTEMPT_STATES
        self.assertEqual(
            set(start["properties"]["state"]["enum"]),
            expected_attempt_states,
        )
        attempt_read = _projected_schema(
            "execution_attempt_read_response.v1.schema.json"
        )
        self.assertEqual(
            set(attempt_read["properties"]["state"]["enum"]),
            expected_attempt_states,
        )

    def test_response_shapes_match_projected_schemas(self) -> None:
        response_fields = {
            "hello_response.v1.schema.json": (
                provider_hello_contract._RESPONSE_FIELDS
            ),
            "execution_attempt_start_response.v1.schema.json": (
                attempt_start_contract._RESPONSE_FIELDS
            ),
            "execution_attempt_read_response.v1.schema.json": (
                attempt_read_contract._RESPONSE_FIELDS
            ),
            "execution_attempt_progress_response.v1.schema.json": (
                attempt_progress_contract._RESPONSE_FIELDS
            ),
            "execution_attempt_complete_response.v1.schema.json": (
                attempt_outcome_contract._COMPLETE_RESPONSE_FIELDS
            ),
            "execution_attempt_fail_response.v1.schema.json": (
                attempt_outcome_contract._FAIL_RESPONSE_FIELDS
            ),
            "job_input_read_response.v1.schema.json": (
                job_input_contract._RESPONSE_FIELDS
            ),
            "jobs_list_response.v1.schema.json": job_feed_contract._PAGE_FIELDS,
            "execution_attempts_list_response.v1.schema.json": (
                inventory_contract._PAGE_FIELDS
            ),
        }
        for filename, expected_fields in response_fields.items():
            with self.subTest(schema=filename):
                schema = _projected_schema(filename)
                self.assertIs(schema["additionalProperties"], False)
                self.assertEqual(set(schema["required"]), expected_fields)
                self.assertEqual(set(schema["properties"]), expected_fields)

        jobs = _projected_schema("jobs_list_response.v1.schema.json")
        item = jobs["properties"]["jobs"]["items"]
        self.assertIs(item["additionalProperties"], False)
        self.assertEqual(set(item["required"]), job_feed_contract._ITEM_FIELDS)
        self.assertEqual(set(item["properties"]), job_feed_contract._ITEM_FIELDS)

        inventory = _projected_schema(
            "execution_attempts_list_response.v1.schema.json"
        )
        attempt = inventory["properties"]["attempts"]["items"]
        self.assertIs(attempt["additionalProperties"], False)
        self.assertEqual(
            set(attempt["required"]),
            inventory_contract._ITEM_FIELDS,
        )
        self.assertEqual(
            set(attempt["properties"]),
            inventory_contract._ITEM_FIELDS,
        )

    def test_hello_request_values_match_projected_schema(self) -> None:
        request = _projected_schema("hello_request.v1.schema.json")
        properties = request["properties"]
        offering = properties["analysis_offerings"]
        offering_properties = offering["items"]["properties"]
        self.assertEqual(
            properties["display_name"]["maxLength"],
            provider_hello_contract._MAX_DISPLAY_NAME_CHARACTERS,
        )
        self.assertEqual(
            properties["description"]["maxLength"],
            provider_hello_contract.MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
        )
        self.assertEqual(
            offering["maxItems"],
            provider_hello_contract._MAX_ANALYSIS_OFFERINGS,
        )
        self.assertEqual(
            offering_properties["analysis_kind_ref"]["maxLength"],
            MAX_ANALYSIS_KIND_REF_CHARS,
        )
        self.assertEqual(
            offering_properties["description"]["maxLength"],
            provider_hello_contract.MAX_PROVIDER_HELLO_DESCRIPTION_CHARACTERS,
        )
        self.assertEqual(
            properties["schema_id"]["const"],
            provider_hello_contract.PROVIDER_HELLO_REQUEST_SCHEMA_ID,
        )
        response = _projected_schema("hello_response.v1.schema.json")
        self.assertEqual(
            response["properties"]["schema_id"]["const"],
            provider_hello_contract.PROVIDER_HELLO_RESPONSE_SCHEMA_ID,
        )

    def test_signing_credential_parser_matches_projected_envelope(self) -> None:
        schema = _projected_schema("provider_private_signing.v1.schema.json")
        self.assertEqual(set(schema["required"]), startup_documents._CREDENTIAL_FIELDS)
        self.assertEqual(
            schema["properties"]["schema_id"]["const"],
            startup_documents._CREDENTIAL_SCHEMA_ID,
        )
        self.assertEqual(
            frozenset(schema["properties"]["profile"]["enum"]),
            signing_identity._SIGNING_PROFILES,
        )
        provider_ref = schema["properties"]["principal_ref"]
        self.assertEqual(
            provider_ref["maxLength"],
            resource_ref_contract.MAX_PROVIDER_REF_CHARS,
        )
        self.assertEqual(
            provider_ref["pattern"],
            f"^{resource_ref_contract._PROVIDER_REF.pattern}(?![\\s\\S])",
        )
        credential_ref = schema["properties"]["credential_ref"]
        self.assertEqual(
            credential_ref["maxLength"],
            signing_identity.MAX_CREDENTIAL_REF_CHARS,
        )
        self.assertEqual(
            credential_ref["pattern"],
            f"^{signing_identity._CREDENTIAL_REF.pattern}(?![\\s\\S])",
        )

    def test_job_feed_runtime_boundary_matches_projected_schema(self) -> None:
        raw = (
            PROJECTION_ROOT / "schemas/jobs_list_response.v1.schema.json"
        ).read_bytes()
        schema = parse_canonical_json_bytes(raw[:-1])
        self.assertEqual(schema["$id"], JOBS_LIST_RESPONSE_SCHEMA_ID)
        self.assertEqual(
            schema["properties"]["has_provider_execution_attempt"],
            {"type": "boolean"},
        )
        self.assertEqual(
            schema["properties"]["jobs"]["maxItems"],
            protocol_values.MAX_JOB_FEED_PAGE_ITEMS,
        )

    def test_attempt_inventory_runtime_boundary_matches_projected_schema(self) -> None:
        schema = _projected_schema(
            "execution_attempts_list_response.v1.schema.json"
        )
        self.assertEqual(
            schema["$id"],
            inventory_contract.EXECUTION_ATTEMPT_INVENTORY_RESPONSE_SCHEMA_ID,
        )
        self.assertEqual(
            schema["properties"]["attempts"]["maxItems"],
            inventory_contract.MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
        )
        route = parse_canonical_json_bytes(
            (
                PROJECTION_ROOT
                / "route_facts/execution_attempts_list.v1.json"
            ).read_bytes()[:-1]
        )
        query = {item["name"]: item for item in route["query_parameters"]}
        self.assertEqual(
            route["max_query_bytes"],
            inventory_contract.MAX_EXECUTION_ATTEMPT_INVENTORY_QUERY_BYTES,
        )
        self.assertEqual(
            query["state"]["schema"],
            {"const": "in_progress", "type": "string"},
        )
        self.assertEqual(
            query["limit"]["schema"]["maximum"],
            inventory_contract.MAX_EXECUTION_ATTEMPT_INVENTORY_ITEMS,
        )
        self.assertEqual(
            query["cursor"]["schema"]["pattern"],
            f"^{inventory_contract._CURSOR.pattern}(?![\\s\\S])",
        )
        attempt = schema["properties"]["attempts"]["items"]["properties"]
        self.assertEqual(attempt["state"], {"const": "in_progress"})
        self.assertEqual(
            attempt["started_at"]["pattern"],
            f"^{protocol_values._API_UTC_TIMESTAMP.pattern}(?![\\s\\S])",
        )


def _projected_schema(filename: str) -> dict[str, object]:
    raw = (PROJECTION_ROOT / "schemas" / filename).read_bytes()
    document = parse_canonical_json_bytes(raw[:-1])
    assert isinstance(document, dict)
    return document


if __name__ == "__main__":
    unittest.main()
