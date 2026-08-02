from __future__ import annotations

import asyncio
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from magnet_provider.provider_status import (
    ProviderStatusBoard,
    StatusPublishError,
    _replace_status,
    read_provider_status,
)


class ProviderStatusTests(unittest.TestCase):
    def test_status_replace_is_exact_private_and_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.status"
            _replace_status(path, "ready")
            self.assertEqual(path.read_bytes(), b"ready\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            _replace_status(path, "unready:processor")
            self.assertEqual(path.read_bytes(), b"unready:processor\n")
            self.assertEqual(read_provider_status(path), "unready:processor")
            retired_status = "unready:" + "runner"
            path.write_bytes(retired_status.encode("ascii") + b"\n")
            with self.assertRaisesRegex(ValueError, "status is invalid"):
                read_provider_status(path)
            self.assertEqual(list(path.parent.glob(".provider.status.*")), [])
            with self.assertRaises(ValueError):
                _replace_status(path, "private-job-state")
            path.write_bytes(b"ready\ntrailing")
            with self.assertRaises(ValueError):
                read_provider_status(path)

    def test_status_read_rejects_oversized_input_at_the_bounded_reader(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.status"
            path.write_bytes(b"x" * 64)

            with self.assertRaisesRegex(
                ValueError, "provider local file is too large"
            ):
                read_provider_status(path)

    def test_status_replace_failure_removes_its_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "provider.status"
            with patch(
                "magnet_provider.provider_status.os.replace",
                side_effect=OSError("private replace failure"),
            ), self.assertRaises(StatusPublishError):
                _replace_status(path, "ready")

            self.assertFalse(path.exists())
            self.assertEqual(list(path.parent.glob(".provider.status.*")), [])

    def test_status_board_derives_one_lane_precedence(self) -> None:
        board = _status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_processor_ready("e01", False)
            board.set_processor_ready("e01", True)
            board.set_feed_available("e01", True)
            board.set_analysis_available("e01", False)
            board.set_attempt_observation_available("e01", False)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            [
                "unready:processor",
                "unready:server_a",
                "ready",
                "unready:analysis",
                "unready:server_a",
            ],
        )

    def test_status_board_derives_terminal_and_process_precedence(self) -> None:
        board = _ready_status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_terminal_redelivery("e01", True)
            board.set_hold(
                implementation_ref="e01",
                status="held:reconciliation",
            )
            board.publish_fatal()
            board.publish_stopping()

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            [
                "unready:terminal_redelivery",
                "held:reconciliation",
                "unready:fatal",
                "stopping",
            ],
        )

    def test_status_board_requires_every_lane_to_be_ready(self) -> None:
        board = ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_processor_ready("first", False)
            board.set_processor_ready("second", True)
            board.set_feed_available("second", True)
            board.set_processor_ready("first", True)
            board.set_feed_available("first", True)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:processor", "unready:server_a", "ready"],
        )

    def test_status_board_exposes_recovery_before_runtime_activation(self) -> None:
        board = ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_terminal_redelivery("first", True)
            board.set_terminal_redelivery("first", False)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:terminal_redelivery", "unready:processor"],
        )

    def test_status_board_reveals_retained_lower_precedence(self) -> None:
        board = ProviderStatusBoard(
            Path("/unused"), ("first", "second"), asyncio.Event()
        )
        with patch("magnet_provider.provider_status._replace_status") as publish:
            for key in ("first", "second"):
                board.set_processor_ready(key, True)
                board.set_feed_available(key, True)
            publish.reset_mock()
            board.set_analysis_available("second", False)
            board.set_processor_ready("first", False)
            board.set_processor_ready("first", True)

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:analysis", "unready:processor", "unready:analysis"],
        )

    def test_terminal_revalidation_resets_processor_and_lane_health(self) -> None:
        board = _ready_status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_analysis_available("e01", False)
            board.set_attempt_observation_available("e01", False)
            board.set_terminal_redelivery("e01", True)
            board.revalidate_processor_after_terminal("e01")

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            [
                "unready:analysis",
                "unready:server_a",
                "unready:terminal_redelivery",
                "unready:processor",
            ],
        )

    def test_status_board_suppresses_same_projection(self) -> None:
        board = _status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_processor_ready("e01", False)
            board.set_processor_ready("e01", False)

        publish.assert_called_once_with(Path("/unused"), "unready:processor")

    def test_status_board_retries_an_unconfirmed_projection(self) -> None:
        board = _status_board()
        with patch(
            "magnet_provider.provider_status._replace_status",
            side_effect=(StatusPublishError(), None),
        ) as publish:
            with self.assertRaises(StatusPublishError):
                board.set_processor_ready("e01", False)
            board.set_processor_ready("e01", False)

        self.assertEqual(publish.call_count, 2)

    def test_status_board_keeps_stopping_monotonic(self) -> None:
        board = _status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_processor_ready("e01", False)
            board.publish_stopping()
            board.set_processor_ready("e01", True)
            board.publish_fatal()

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            ["unready:processor", "stopping"],
        )


def _status_board() -> ProviderStatusBoard:
    return ProviderStatusBoard(Path("/unused"), ("e01",), asyncio.Event())


def _ready_status_board() -> ProviderStatusBoard:
    board = _status_board()
    with patch("magnet_provider.provider_status._replace_status"):
        board.set_processor_ready("e01", True)
        board.set_feed_available("e01", True)
    return board


if __name__ == "__main__":
    unittest.main()
