from __future__ import annotations

import ast
import unittest


def _start_route_call(**changes: str) -> ast.Call:
    values = {
        "name": '"execution_attempt_start"',
        "method": '"POST"',
        "raw_path": 'b"/provider/v1/execution-attempts/start"',
        "requires_content_digest": "True",
        "max_body_bytes": "4096",
        "request_schema_id": "PROVIDER_EXECUTION_ATTEMPT_START_REQUEST_SCHEMA_ID",
    }
    values.update(changes)
    source = "EXECUTION_ATTEMPT_START_ROUTE = ProviderRouteContract(\n" + "".join(
        f"    {name}={value},\n" for name, value in values.items()
    ) + ")\n"
    assignment = ast.parse(source).body[0]
    assert isinstance(assignment, ast.Assign)
    assert isinstance(assignment.value, ast.Call)
    return assignment.value


class StartRouteProjectionTests(unittest.TestCase):
    def test_route_identity_keywords_are_exact(self) -> None:
        from render_upstream_projection import _require_start_route_call

        self.assertEqual(_require_start_route_call(_start_route_call()), ("execution_attempt_start", 4096))
        for change in (
            {"name": '"other"'},
            {"method": '"GET"'},
            {"raw_path": 'b"/wrong"'},
            {"requires_content_digest": "False"},
            {"requires_content_digest": "1"},
            {"request_schema_id": "OTHER_SCHEMA_ID"},
        ):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, "has drifted"):
                    _require_start_route_call(_start_route_call(**change))


if __name__ == "__main__":
    unittest.main()
