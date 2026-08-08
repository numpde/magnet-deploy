from __future__ import annotations

from copy import deepcopy
import unittest


_REQUEST_SCHEMA_ID = "nmr.provider.execution_attempt_start_request.v1"
_ALTERNATE_REQUEST_SCHEMA_ID = (
    "nmr.provider.execution_attempt_start_request.v1-a"
)
_RESPONSE_SCHEMA_ID = "nmr.provider.execution_attempt_start_response.v1"
_BAD_REQUEST_TYPE = "urn:nmr-api:problem:bad-request"
_UNAVAILABLE_TYPE = "urn:nmr-api:problem:service-unavailable"


def _problem_response(problem_type: str) -> dict[str, object]:
    return {
        "content": {
            "application/problem+json": {
                "schema": {
                    "type": "object",
                    "properties": {
                        "type": {"const": problem_type},
                    },
                }
            }
        }
    }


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
                "400": _problem_response(_BAD_REQUEST_TYPE),
                "503": _problem_response(_UNAVAILABLE_TYPE),
            },
            "x-nmr-max-query-bytes": 0,
            "x-nmr-max-response-bytes": 65536,
            "x-nmr-request-schema-id": _REQUEST_SCHEMA_ID,
            "x-nmr-requires-content-digest": True,
            "x-nmr-response-schema-id": _RESPONSE_SCHEMA_ID,
        },
    )


def _schemas() -> dict[str, dict[str, object]]:
    return {
        "request.json": {"$id": _REQUEST_SCHEMA_ID},
        "alternate_request.json": {"$id": _ALTERNATE_REQUEST_SCHEMA_ID},
        "response.json": {"$id": _RESPONSE_SCHEMA_ID},
    }


def _family_operation() -> tuple[str, str, dict[str, object]]:
    operation = deepcopy(_operation())
    document = operation[2]
    del document["x-nmr-request-schema-id"]
    document["x-nmr-request-schema-ids"] = [
        _REQUEST_SCHEMA_ID,
        _ALTERNATE_REQUEST_SCHEMA_ID,
    ]
    document["x-nmr-preferred-request-schema-id"] = _ALTERNATE_REQUEST_SCHEMA_ID
    document["requestBody"] = {
        "content": {
            "application/json": {
                "schema": {
                    "discriminator": {
                        "mapping": {
                            _REQUEST_SCHEMA_ID: (
                                f"#/components/schemas/{_REQUEST_SCHEMA_ID}"
                            ),
                            _ALTERNATE_REQUEST_SCHEMA_ID: (
                                "#/components/schemas/"
                                f"{_ALTERNATE_REQUEST_SCHEMA_ID}"
                            ),
                        },
                        "propertyName": "schema_id",
                    },
                    "oneOf": [
                        {
                            "$ref": (
                                f"#/components/schemas/{_REQUEST_SCHEMA_ID}"
                            )
                        },
                        {
                            "$ref": (
                                "#/components/schemas/"
                                f"{_ALTERNATE_REQUEST_SCHEMA_ID}"
                            )
                        },
                    ],
                }
            }
        },
        "required": True,
    }
    return operation


class RouteProjectionTests(unittest.TestCase):
    def test_projects_the_complete_consumed_operation_contract(self) -> None:
        from render_upstream_projection import _route_fact

        route_fact = _route_fact(
            route_name="execution_attempt_start",
            operation=_operation(),
            schemas=_schemas(),
        )
        self.assertEqual(
            route_fact,
            {
                "max_query_bytes": 0,
                "max_response_body_bytes": 65536,
                "method": "POST",
                "preferred_request_schema_id": _REQUEST_SCHEMA_ID,
                "problem_statuses": [400, 503],
                "problem_types_by_status": {
                    "400": _BAD_REQUEST_TYPE,
                    "503": _UNAVAILABLE_TYPE,
                },
                "query_parameters": [],
                "raw_path": "/provider/v1/execution-attempts/start",
                "request_content_type": "application/json",
                "request_schema_ids": [_REQUEST_SCHEMA_ID],
                "requires_content_digest": True,
                "response_cache_control": "no-store",
                "response_content_type": "application/json",
                "response_schema_id": _RESPONSE_SCHEMA_ID,
                "route_name": "execution_attempt_start",
            },
        )
        self.assertIs(type(route_fact["max_response_body_bytes"]), int)
        self.assertIs(type(route_fact["max_query_bytes"]), int)
        self.assertIs(type(route_fact["requires_content_digest"]), bool)

    def test_rejects_incoherent_published_operation_policy(self) -> None:
        from render_upstream_projection import _route_fact

        for field, value in (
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

        integer_required = deepcopy(_operation())
        integer_required[2]["requestBody"]["required"] = 1
        with self.assertRaisesRegex(ValueError, "request body policy has drifted"):
            _route_fact(
                route_name="execution_attempt_start",
                operation=integer_required,
                schemas=_schemas(),
            )

    def test_projects_every_member_and_preference_from_request_family(self) -> None:
        from render_upstream_projection import _route_fact

        route_fact = _route_fact(
            route_name="execution_attempt_start",
            operation=_family_operation(),
            schemas=_schemas(),
        )

        self.assertEqual(
            route_fact["request_schema_ids"],
            [_REQUEST_SCHEMA_ID, _ALTERNATE_REQUEST_SCHEMA_ID],
        )
        self.assertEqual(
            route_fact["preferred_request_schema_id"],
            _ALTERNATE_REQUEST_SCHEMA_ID,
        )
        self.assertEqual(route_fact["request_content_type"], "application/json")
        self.assertNotIn("request_schema_id", route_fact)

    def test_rejects_problem_without_one_exact_type_identity(self) -> None:
        from render_upstream_projection import _route_fact

        for name, response in (
            ("missing content", {}),
            ("wrong media type", {"content": {"application/json": {}}}),
            (
                "missing type const",
                {
                    "content": {
                        "application/problem+json": {
                            "schema": {"type": "object", "properties": {}}
                        }
                    }
                },
            ),
        ):
            with self.subTest(name=name):
                operation = deepcopy(_operation())
                operation[2]["responses"]["400"] = response
                with self.assertRaisesRegex(ValueError, "problem response has drifted"):
                    _route_fact(
                        route_name="execution_attempt_start",
                        operation=operation,
                        schemas=_schemas(),
                    )

    def test_rejects_malformed_request_family(self) -> None:
        from render_upstream_projection import _route_fact

        malformed: list[tuple[str, dict[str, object]]] = []

        mixed = deepcopy(_family_operation()[2])
        mixed["x-nmr-request-schema-id"] = _REQUEST_SCHEMA_ID
        malformed.append(("mixed singular and family", mixed))

        for name, schema_ids in (
            (
                "plural is not a list",
                (_REQUEST_SCHEMA_ID, _ALTERNATE_REQUEST_SCHEMA_ID),
            ),
            ("plural is empty", []),
            ("plural has one member", [_REQUEST_SCHEMA_ID]),
            ("plural has an empty member", [_REQUEST_SCHEMA_ID, ""]),
            ("plural has a non-string member", [_REQUEST_SCHEMA_ID, 1]),
            ("plural has duplicates", [_REQUEST_SCHEMA_ID, _REQUEST_SCHEMA_ID]),
        ):
            document = deepcopy(_family_operation()[2])
            document["x-nmr-request-schema-ids"] = schema_ids
            malformed.append((name, document))

        missing_preferred = deepcopy(_family_operation()[2])
        del missing_preferred["x-nmr-preferred-request-schema-id"]
        malformed.append(("preferred is missing", missing_preferred))

        preferred_without_plural = deepcopy(_operation()[2])
        preferred_without_plural["x-nmr-preferred-request-schema-id"] = (
            _REQUEST_SCHEMA_ID
        )
        malformed.append(("preferred has no plural", preferred_without_plural))

        nonmember_preferred = deepcopy(_family_operation()[2])
        nonmember_preferred["x-nmr-preferred-request-schema-id"] = "unknown"
        malformed.append(("preferred is not a member", nonmember_preferred))

        optional_request_body = deepcopy(_family_operation()[2]["requestBody"])
        optional_request_body["required"] = False
        integer_required = deepcopy(_family_operation()[2]["requestBody"])
        integer_required["required"] = 1
        for name, request_body in (
            ("request body is missing", None),
            ("request body is optional", optional_request_body),
            ("request body required is integer", integer_required),
            ("request media type drifted", {"content": {}, "required": True}),
        ):
            document = deepcopy(_family_operation()[2])
            if request_body is None:
                del document["requestBody"]
            else:
                document["requestBody"] = request_body
            malformed.append((name, document))

        ref_drift = deepcopy(_family_operation()[2])
        ref_drift["requestBody"]["content"]["application/json"]["schema"][
            "oneOf"
        ][0]["$ref"] = "#/components/schemas/unknown"
        malformed.append(("oneOf ref drifted", ref_drift))

        reversed_refs = deepcopy(_family_operation()[2])
        schema = reversed_refs["requestBody"]["content"]["application/json"][
            "schema"
        ]
        schema["oneOf"].reverse()
        malformed.append(("oneOf order drifted", reversed_refs))

        mapping_drift = deepcopy(_family_operation()[2])
        mapping = mapping_drift["requestBody"]["content"]["application/json"][
            "schema"
        ]["discriminator"]["mapping"]
        mapping[_ALTERNATE_REQUEST_SCHEMA_ID] = "#/components/schemas/unknown"
        malformed.append(("discriminator mapping drifted", mapping_drift))

        discriminator_drift = deepcopy(_family_operation()[2])
        discriminator = discriminator_drift["requestBody"]["content"][
            "application/json"
        ]["schema"]["discriminator"]
        discriminator["propertyName"] = "kind"
        malformed.append(("discriminator property drifted", discriminator_drift))

        for name, document in malformed:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "drifted"):
                    _route_fact(
                        route_name="execution_attempt_start",
                        operation=(
                            "POST",
                            "/provider/v1/execution-attempts/start",
                            document,
                        ),
                        schemas=_schemas(),
                    )

    def test_rejects_request_body_without_schema_extensions(self) -> None:
        from render_upstream_projection import _route_fact

        operation = deepcopy(_operation())
        del operation[2]["x-nmr-request-schema-id"]

        with self.assertRaisesRegex(ValueError, "bodyless upstream route"):
            _route_fact(
                route_name="execution_attempt_start",
                operation=operation,
                schemas=_schemas(),
            )

    def test_rejects_unknown_nonpreferred_family_member(self) -> None:
        from render_upstream_projection import _route_fact

        operation = _family_operation()
        document = operation[2]
        unknown = "nmr.provider.execution_attempt_start_request.unknown"
        document["x-nmr-request-schema-ids"] = [_REQUEST_SCHEMA_ID, unknown]
        document["x-nmr-preferred-request-schema-id"] = _REQUEST_SCHEMA_ID
        document["requestBody"]["content"]["application/json"]["schema"] = {
            "discriminator": {
                "mapping": {
                    _REQUEST_SCHEMA_ID: f"#/components/schemas/{_REQUEST_SCHEMA_ID}",
                    unknown: f"#/components/schemas/{unknown}",
                },
                "propertyName": "schema_id",
            },
            "oneOf": [
                {"$ref": f"#/components/schemas/{_REQUEST_SCHEMA_ID}"},
                {"$ref": f"#/components/schemas/{unknown}"},
            ],
        }

        with self.assertRaisesRegex(ValueError, "route policy has drifted"):
            _route_fact(
                route_name="execution_attempt_start",
                operation=operation,
                schemas=_schemas(),
            )


if __name__ == "__main__":
    unittest.main()
