from __future__ import annotations

import ast
import unittest


def _route_call(**changes: str) -> ast.Call:
    values = {
        "name": '"execution_attempt_start"',
        "method": '"POST"',
        "raw_path": 'b"/provider/v1/execution-attempts/start"',
        "requires_content_digest": "True",
        "max_body_bytes": "4096",
        "max_query_bytes": "0",
        "request_content_type": 'b"application/json"',
        "response_content_type": 'b"application/json"',
    }
    values.update(changes)
    source = "ROUTE = ProviderRouteContract(\n" + "".join(
        f"    {name}={value},\n" for name, value in values.items()
    ) + ")\n"
    assignment = ast.parse(source).body[0]
    assert isinstance(assignment, ast.Assign)
    assert isinstance(assignment.value, ast.Call)
    return assignment.value


class RouteProjectionTests(unittest.TestCase):
    def test_measures_consumed_route_literals(self) -> None:
        from render_upstream_projection import ROUTE_FACT_SPECS, _require_route_call

        spec = next(
            item
            for item in ROUTE_FACT_SPECS
            if item.route_name == "execution_attempt_start"
        )
        self.assertEqual(
            _require_route_call(_route_call(), spec=spec),
            {
                "max_body_bytes": 4096,
                "max_query_bytes": 0,
                "method": "POST",
                "raw_path": "/provider/v1/execution-attempts/start",
                "request_content_type": "application/json",
                "requires_content_digest": True,
                "response_content_type": "application/json",
                "route_name": "execution_attempt_start",
            },
        )

    def test_rejects_nonliteral_or_incoherent_route_policy(self) -> None:
        from render_upstream_projection import ROUTE_FACT_SPECS, _require_route_call

        spec = next(
            item
            for item in ROUTE_FACT_SPECS
            if item.route_name == "execution_attempt_start"
        )
        for change in (
            {"name": '"wrong"'},
            {"method": "METHOD"},
            {"raw_path": 'b"relative"'},
            {"max_query_bytes": "-1"},
            {"request_content_type": "None"},
        ):
            with self.subTest(change=change):
                with self.assertRaisesRegex(ValueError, "drifted|literal"):
                    _require_route_call(_route_call(**change), spec=spec)


if __name__ == "__main__":
    unittest.main()
