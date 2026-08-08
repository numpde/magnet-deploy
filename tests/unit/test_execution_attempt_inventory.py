from __future__ import annotations

from datetime import UTC, datetime
import unittest

from magnet_provider.canonical_json import canonical_json_bytes
from magnet_provider.execution_attempt_inventory import (
    ExecutionAttemptInventoryError,
    ExecutionAttemptInventoryPage,
    InProgressExecutionAttempt,
    parse_execution_attempt_inventory_page,
    render_execution_attempt_inventory_query,
    require_provider_execution_attempt_inventory_client,
)


_ATTEMPT_REF = "execution_attempt:sha256:" + "1" * 64


class ExecutionAttemptInventoryPortTests(unittest.TestCase):
    def test_retains_exact_client_without_invocation(self) -> None:
        class Client:
            def read_execution_attempt_inventory_page(self) -> None:
                raise AssertionError("validator invoked inventory client")

        client = Client()

        self.assertIs(
            require_provider_execution_attempt_inventory_client(client),
            client,
        )

    def test_rejects_missing_or_noncallable_port(self) -> None:
        noncallable = type(
            "Client",
            (),
            {"read_execution_attempt_inventory_page": None},
        )()
        for value in (object(), noncallable):
            with self.subTest(value=type(value).__name__), self.assertRaises(TypeError):
                require_provider_execution_attempt_inventory_client(value)


class ExecutionAttemptInventoryQueryTests(unittest.TestCase):
    def test_renders_one_exact_fixed_view_query(self) -> None:
        self.assertEqual(
            render_execution_attempt_inventory_query(limit=1),
            b"state=in_progress&limit=1",
        )
        self.assertEqual(
            render_execution_attempt_inventory_query(limit=100, cursor="YWJj"),
            b"state=in_progress&limit=100&cursor=YWJj",
        )

    def test_rejects_invalid_limit_and_cursor(self) -> None:
        for value in (True, 0, 101, "1"):
            with self.subTest(limit=value), self.assertRaises(
                ExecutionAttemptInventoryError
            ):
                render_execution_attempt_inventory_query(limit=value)
        for value in ("", "not+base64", object()):
            with self.subTest(cursor=value), self.assertRaises(
                ExecutionAttemptInventoryError
            ):
                render_execution_attempt_inventory_query(limit=1, cursor=value)


class ExecutionAttemptInventoryPageTests(unittest.TestCase):
    def test_parses_exact_items_and_cursor(self) -> None:
        raw = _page(
            _item(
                execution_attempt_ref="execution_attempt:sha256:" + "1" * 64,
                started_at="2026-08-08T12:00:00Z",
            ),
            _item(
                execution_attempt_ref="execution_attempt:sha256:" + "2" * 64,
                started_at="2026-08-08T11:00:00.123456Z",
            ),
            next_cursor="YWJj",
        )

        page = parse_execution_attempt_inventory_page(raw, limit=2)

        self.assertEqual(
            page,
            ExecutionAttemptInventoryPage(
                attempts=(
                    InProgressExecutionAttempt(
                        analysis_kind_ref="mol_from_1h_peaks",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "1" * 64
                        ),
                        job_ref="job:alpha",
                        provider_attempt_key="provider-attempt.alpha",
                        started_at=datetime(2026, 8, 8, 12, tzinfo=UTC),
                    ),
                    InProgressExecutionAttempt(
                        analysis_kind_ref="mol_from_1h_peaks",
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "2" * 64
                        ),
                        job_ref="job:alpha",
                        provider_attempt_key="provider-attempt.alpha",
                        started_at=datetime(
                            2026,
                            8,
                            8,
                            11,
                            microsecond=123456,
                            tzinfo=UTC,
                        ),
                    ),
                ),
                next_cursor="YWJj",
            ),
        )

    def test_rejects_invalid_page_and_item_shapes(self) -> None:
        cases = (
            (b"not-json", "invalid_response_json"),
            (canonical_json_bytes({}), "invalid_response_shape"),
            (
                _page(schema_id="wrong"),
                "wrong_response_schema_id",
            ),
            (
                _page(_item(state="succeeded")),
                "invalid_attempt_state",
            ),
            (
                _page(_item(started_at="not-a-time")),
                "started_at",
            ),
            (
                _page(_item(provider_attempt_key="bad key")),
                "provider_attempt_key",
            ),
        )
        for raw, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ExecutionAttemptInventoryError,
                reason,
            ):
                parse_execution_attempt_inventory_page(raw, limit=1)

    def test_rejects_cardinality_duplicates_and_order_drift(self) -> None:
        duplicate = _page(_item(), _item())
        unordered = _page(
            _item(
                execution_attempt_ref="execution_attempt:sha256:" + "2" * 64,
                started_at="2026-08-08T11:00:00Z",
            ),
            _item(
                execution_attempt_ref="execution_attempt:sha256:" + "1" * 64,
                started_at="2026-08-08T12:00:00Z",
            ),
        )
        cases = (
            (
                _page(
                    _item(),
                    _item(
                        execution_attempt_ref=(
                            "execution_attempt:sha256:" + "2" * 64
                        )
                    ),
                ),
                1,
                "too_many_attempts",
            ),
            (duplicate, 2, "duplicate_execution_attempt_ref"),
            (unordered, 2, "invalid_attempt_order"),
            (_page(next_cursor="YWJj"), 1, "empty_page_with_cursor"),
            (_page(_item(), next_cursor="YWJj"), 2, "partial_page_with_cursor"),
        )
        for raw, limit, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(
                ExecutionAttemptInventoryError,
                reason,
            ):
                parse_execution_attempt_inventory_page(raw, limit=limit)

    def test_value_types_are_exact(self) -> None:
        item = InProgressExecutionAttempt(
            analysis_kind_ref="mol_from_1h_peaks",
            execution_attempt_ref=_ATTEMPT_REF,
            job_ref="job:alpha",
            provider_attempt_key="provider-attempt.alpha",
            started_at=datetime(2026, 8, 8, tzinfo=UTC),
        )

        class ItemSubclass(InProgressExecutionAttempt):
            pass

        subclass = ItemSubclass(
            analysis_kind_ref=item.analysis_kind_ref,
            execution_attempt_ref=item.execution_attempt_ref,
            job_ref=item.job_ref,
            provider_attempt_key=item.provider_attempt_key,
            started_at=item.started_at,
        )
        with self.assertRaisesRegex(ExecutionAttemptInventoryError, "attempts_type"):
            ExecutionAttemptInventoryPage(attempts=(subclass,), next_cursor=None)


def _item(**changes: object) -> dict[str, object]:
    return {
        "analysis_kind_ref": "mol_from_1h_peaks",
        "execution_attempt_ref": _ATTEMPT_REF,
        "job_ref": "job:alpha",
        "provider_attempt_key": "provider-attempt.alpha",
        "started_at": "2026-08-08T12:00:00Z",
        "state": "in_progress",
        **changes,
    }


def _page(
    *attempts: dict[str, object],
    next_cursor: str | None = None,
    schema_id: str = "nmr.provider.execution_attempts.list.response.v1",
) -> bytes:
    return canonical_json_bytes(
        {
            "attempts": list(attempts),
            "next_cursor": next_cursor,
            "schema_id": schema_id,
        }
    )


if __name__ == "__main__":
    unittest.main()
