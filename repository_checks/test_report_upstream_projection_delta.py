from __future__ import annotations

from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


class ProjectionDeltaReportTests(unittest.TestCase):
    def test_reports_consumed_contract_changes_by_kind(self) -> None:
        from repository_checks.report_upstream_projection_delta import report_projection_delta

        (base_route, base_schema) = _documents()
        candidate_route = deepcopy(base_route)

        candidate_route["problem_statuses"].append(429)
        candidate_schema = deepcopy(base_schema)

        candidate_schema["description"] = (
            "new\n"
            "meaning"
        )

        candidate_schema["properties"]["state"]["enum"].append("expired")
        candidate_schema["properties"]["payload"]["maxLength"] = 2048

        candidate_schema["required"].append("payload")

        with TemporaryDirectory() as temporary:
            root = Path(temporary)

            base = _write_projection(
                root / "base",
                revision="a" * 40,
                route=base_route,
                schema=base_schema,
            )

            candidate = _write_projection(
                root / "candidate",
                revision="b" * 40,
                route=candidate_route,
                schema=candidate_schema,
            )

            output = StringIO()

            report_projection_delta(base, candidate, output=output)

        self.assertEqual(
            output.getvalue(),
            f"Provider contract projection delta\n"
            f"base:      {'a' * 40}\n"
            f"candidate: {'b' * 40}\n"
            f"\n"
            f"route changes (1)\n"
            f"  execution_attempt_start /problem_statuses\n"
            f"    [400,503] -> [400,503,429]\n"
            f"\n"
            f"schema changes (1)\n"
            f"  nmr.provider.execution_attempt_start_request.v1 /required\n"
            f'    ["schema_id"] -> ["schema_id","payload"]\n'
            f"\n"
            f"enum changes (1)\n"
            f"  nmr.provider.execution_attempt_start_request.v1 /properties/state/enum\n"
            f'    absent -> "expired"\n'
            f"\n"
            f"limit changes (1)\n"
            f"  nmr.provider.execution_attempt_start_request.v1 /properties/payload/maxLength\n"
            f"    1024 -> 2048\n"
            f"\n"
            f"description changes (1)\n"
            f"  nmr.provider.execution_attempt_start_request.v1 /description\n"
            f'    "old meaning" -> "new\\nmeaning"\n'
            f"\n"
            f"summary: routes=1 schemas=1 enums=1 limits=1 descriptions=1\n",
        )

    def test_ignores_derived_manifest_facts_and_enum_order(self) -> None:
        from repository_checks.report_upstream_projection_delta import report_projection_delta

        (route, schema) = _documents()
        reordered_schema = deepcopy(schema)

        reordered_schema["properties"]["state"]["enum"].reverse()

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = _write_projection(root / "base", revision="a" * 40, route=route, schema=schema)

            candidate = _write_projection(
                root / "candidate",
                revision="b" * 40,
                route=route,
                schema=reordered_schema,
                inventory_noise=True,
            )

            output = StringIO()

            report_projection_delta(base, candidate, output=output)

        self.assertEqual(
            output.getvalue().splitlines()[-1],
            "summary: routes=0 schemas=0 enums=0 limits=0 descriptions=0",
        )

    def test_reports_added_and_removed_projection_documents_once(self) -> None:
        from repository_checks.report_upstream_projection_delta import report_projection_delta

        (route, schema) = _documents()
        added_route = {**route, "route_name": "jobs_list"}
        replacement_schema = {**schema, "$id": "nmr.provider.jobs_list_response.v1"}

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = _write_projection(root / "base", revision="a" * 40, route=route, schema=schema)

            candidate = _write_projection(
                root / "candidate",
                revision="b" * 40,
                route=(route, added_route),
                schema=replacement_schema,
            )

            output = StringIO()

            report_projection_delta(base, candidate, output=output)

        report = output.getvalue()

        self.assertIn("route changes (1)", report)

        self.assertIn("jobs_list /\n"
            "    absent -> added",
            report)

        self.assertIn("schema changes (2)", report)

        self.assertIn(
            "nmr.provider.execution_attempt_start_request.v1 /\n"
            "    present -> removed",
            report,
        )

        self.assertIn(
            "nmr.provider.jobs_list_response.v1 /\n"
            "    absent -> added",
            report,
        )

    def test_classifies_route_limits_and_whole_enum_changes(self) -> None:
        from repository_checks.report_upstream_projection_delta import report_projection_delta

        (route, schema) = _documents()
        route["max_response_body_bytes"] = 1024

        del schema["properties"]["state"]["enum"]
        candidate_route = {**route, "max_response_body_bytes": 2048}
        candidate_schema = deepcopy(schema)
        candidate_schema["properties"]["state"]["enum"] = ["pending"]

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = _write_projection(root / "base", revision="a" * 40, route=route, schema=schema)

            candidate = _write_projection(
                root / "candidate",
                revision="b" * 40,
                route=candidate_route,
                schema=candidate_schema,
            )

            output = StringIO()

            report_projection_delta(base, candidate, output=output)

        report = output.getvalue()

        self.assertIn(
            "limit changes (1)\n"
            "  execution_attempt_start /max_response_body_bytes\n"
            "    1024 -> 2048",
            report,
        )

        self.assertIn(
            "enum changes (1)\n"
            "  nmr.provider.execution_attempt_start_request.v1 "
            "/properties/state/enum\n"
            '    absent -> ["pending"]',
            report,
        )

    def test_rejects_different_contract_identities_before_output(self) -> None:
        from repository_checks.report_upstream_projection_delta import report_projection_delta

        (route, schema) = _documents()

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = _write_projection(root / "base", revision="a" * 40, route=route, schema=schema)
            candidate = _write_projection(root / "candidate", revision="b" * 40, route=route, schema=schema)
            manifest_path = candidate / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["provider_http_contract_id"] = "another.contract"

            _write_json(manifest_path, manifest)
            output = StringIO()

            with self.assertRaisesRegex(ValueError, "different provider HTTP"):
                report_projection_delta(base, candidate, output=output)

        self.assertEqual(output.getvalue(), "")


def _documents() -> tuple[dict[str, object], dict[str, object]]:
    return (
        {
            "route_name": "execution_attempt_start",
            "method": "POST",
            "problem_statuses": [400, 503],
        },
        {
            "$id": "nmr.provider.execution_attempt_start_request.v1",
            "description": "old meaning",
            "properties": {
                "payload": {"type": "string", "maxLength": 1024},
                "state": {"enum": ["pending", "running"]},
            },
            "required": ["schema_id"],
            "type": "object",
        },
    )


def _write_projection(
    root: Path,
    *,
    revision: str,
    route: dict[str, object] | tuple[dict[str, object], ...],
    schema: dict[str, object] | tuple[dict[str, object], ...],
    inventory_noise: bool = False,
) -> Path:
    route_documents = route if type(route) is tuple else (route,)
    schema_documents = schema if type(schema) is tuple else (schema,)

    (root / "route_facts").mkdir(parents=True)
    (root / "schemas").mkdir()

    manifest = {
        "provider_http_contract_id": "nmr.provider.http.v1",
        "source_revision": revision,
        "route_facts": [
            {
                "byte_length": 1 if inventory_noise else 0,
                "local_path": f"route_facts/route-{index}.json",
                "route_name": document["route_name"],
                "sha256": "noise" if inventory_noise else "stable",
            }
            for (index, document) in enumerate(route_documents)
        ],
        "schemas": [
            {
                "byte_length": 1 if inventory_noise else 0,
                "local_path": f"schemas/schema-{index}.json",
                "schema_id": document["$id"],
                "sha256": "noise" if inventory_noise else "stable",
            }
            for (index, document) in enumerate(schema_documents)
        ],
    }

    _write_json(root / "manifest.json", manifest)

    for (index, document) in enumerate(route_documents):
        _write_json(root / "route_facts" / f"route-{index}.json", document)

    for (index, document) in enumerate(schema_documents):
        _write_json(root / "schemas" / f"schema-{index}.json", document)

    return root


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value) + "\n", encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
