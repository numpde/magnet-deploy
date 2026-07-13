from __future__ import annotations

import ast
import unittest


ROUTES = (
    (
        "execution_attempt_start",
        b"/provider/v1/execution-attempts/start",
        "PROVIDER_EXECUTION_ATTEMPT_START_REQUEST_SCHEMA_ID",
        4_096,
    ),
    (
        "execution_attempt_complete",
        b"/provider/v1/execution-attempts/complete",
        "PROVIDER_EXECUTION_ATTEMPT_COMPLETE_REQUEST_SCHEMA_ID",
        1_048_576,
    ),
    (
        "execution_attempt_fail",
        b"/provider/v1/execution-attempts/fail",
        "PROVIDER_EXECUTION_ATTEMPT_FAIL_REQUEST_SCHEMA_ID",
        4_096,
    ),
)


def _route_call(
    *,
    route_name: str,
    raw_path: bytes,
    request_schema_id: str,
    maximum: int,
    **changes: str,
) -> ast.Call:
    values = {
        "name": repr(route_name),
        "method": '"POST"',
        "raw_path": repr(raw_path),
        "requires_content_digest": "True",
        "max_body_bytes": repr(maximum),
        "request_schema_id": request_schema_id,
    }
    values.update(changes)
    source = "ROUTE = ProviderRouteContract(\n" + "".join(
        f"    {name}={value},\n" for name, value in values.items()
    ) + ")\n"
    assignment = ast.parse(source).body[0]
    assert isinstance(assignment, ast.Assign)
    assert isinstance(assignment.value, ast.Call)
    return assignment.value


class AttemptRouteProjectionTests(unittest.TestCase):
    def test_route_identity_keywords_are_exact(self) -> None:
        from render_upstream_projection import _require_route_call

        for route_name, raw_path, request_schema_id, maximum in ROUTES:
            arguments = {
                "route_name": route_name,
                "raw_path": raw_path,
                "request_schema_id": request_schema_id,
                "maximum": maximum,
            }
            with self.subTest(route_name=route_name):
                self.assertEqual(
                    _require_route_call(
                        _route_call(**arguments),
                        route_name=route_name,
                        raw_path=raw_path,
                        request_schema_id=request_schema_id,
                    ),
                    maximum,
                )
            for change in (
                {"name": '"other"'},
                {"method": '"GET"'},
                {"raw_path": 'b"/wrong"'},
                {"requires_content_digest": "False"},
                {"requires_content_digest": "1"},
                {"max_body_bytes": "True"},
                {"max_body_bytes": "0"},
                {"request_schema_id": "OTHER_SCHEMA_ID"},
            ):
                with self.subTest(route_name=route_name, change=change):
                    with self.assertRaisesRegex(ValueError, "has drifted"):
                        _require_route_call(
                            _route_call(**(arguments | change)),
                            route_name=route_name,
                            raw_path=raw_path,
                            request_schema_id=request_schema_id,
                        )

    def test_rejects_positional_route_arguments(self) -> None:
        from render_upstream_projection import _require_route_call

        call = ast.parse("ProviderRouteContract('wrong')").body[0]
        assert isinstance(call, ast.Expr)
        assert isinstance(call.value, ast.Call)
        with self.assertRaisesRegex(ValueError, "positional arguments"):
            _require_route_call(
                call.value,
                route_name="execution_attempt_start",
                raw_path=b"/provider/v1/execution-attempts/start",
                request_schema_id=(
                    "PROVIDER_EXECUTION_ATTEMPT_START_REQUEST_SCHEMA_ID"
                ),
            )


if __name__ == "__main__":
    unittest.main()
