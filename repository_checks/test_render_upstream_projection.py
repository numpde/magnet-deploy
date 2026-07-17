from __future__ import annotations

from copy import deepcopy
import unittest


_REQUEST_SCHEMA_ID = "nmr.provider.execution_attempt_start_request.v1"
_RESPONSE_SCHEMA_ID = "nmr.provider.execution_attempt_start_response.v1"


def _operation() -> tuple[str, str, dict[str, object]]:
    return (
        "POST",
        "/provider/v1/execution-attempts/start",
        {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "$ref": f"#/components/schemas/{_REQUEST_SCHEMA_ID}"
                        }
                    }
                },
                "required": True,
            },
            "responses": {
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "$ref": (
                                    "#/components/schemas/"
                                    f"{_RESPONSE_SCHEMA_ID}"
                                )
                            }
                        }
                    },
                    "headers": {
                        "Cache-Control": {"schema": {"const": "no-store"}}
                    },
                },
                "400": {},
                "503": {},
            },
            "x-nmr-max-query-bytes": 0,
            "x-nmr-max-request-bytes": 4096,
            "x-nmr-max-response-bytes": 65536,
            "x-nmr-request-schema-id": _REQUEST_SCHEMA_ID,
            "x-nmr-requires-content-digest": True,
            "x-nmr-response-schema-id": _RESPONSE_SCHEMA_ID,
        },
    )


def _schemas() -> dict[str, dict[str, object]]:
    return {
        "request.json": {"$id": _REQUEST_SCHEMA_ID},
        "response.json": {"$id": _RESPONSE_SCHEMA_ID},
    }


class RouteProjectionTests(unittest.TestCase):
    def test_projects_the_consumed_published_operation(self) -> None:
        from render_upstream_projection import _route_fact

        route_fact = _route_fact(
            route_name="execution_attempt_start",
            operation=_operation(),
            schemas=_schemas(),
        )
        self.assertEqual(
            route_fact,
            {
                "max_body_bytes": 4096,
                "max_query_bytes": 0,
                "max_response_body_bytes": 65536,
                "method": "POST",
                "problem_statuses": [400, 503],
                "raw_path": "/provider/v1/execution-attempts/start",
                "request_content_type": "application/json",
                "request_schema_id": _REQUEST_SCHEMA_ID,
                "requires_content_digest": True,
                "response_cache_control": "no-store",
                "response_content_type": "application/json",
                "response_schema_id": _RESPONSE_SCHEMA_ID,
                "route_name": "execution_attempt_start",
            },
        )
        self.assertIs(type(route_fact["max_body_bytes"]), int)
        self.assertIs(type(route_fact["requires_content_digest"]), bool)

    def test_rejects_incoherent_published_operation_policy(self) -> None:
        from render_upstream_projection import _route_fact

        for field, value in (
            ("x-nmr-max-request-bytes", False),
            ("x-nmr-max-query-bytes", -1),
            ("x-nmr-max-response-bytes", 0),
            ("x-nmr-requires-content-digest", 1),
            ("x-nmr-request-schema-id", "unknown"),
        ):
            with self.subTest(field=field):
                operation = deepcopy(_operation())
                operation[2][field] = value
                with self.assertRaisesRegex(ValueError, "drifted"):
                    _route_fact(
                        route_name="execution_attempt_start",
                        operation=operation,
                        schemas=_schemas(),
                    )


if __name__ == "__main__":
    unittest.main()
