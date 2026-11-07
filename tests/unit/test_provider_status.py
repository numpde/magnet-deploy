from __future__ import annotations

import asyncio
from enum import StrEnum
from pathlib import Path
import stat
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from magnet_provider.provider_status import (
    ProviderHoldStatus,
    ProviderStatusBoard,
    StatusPublishError,
    _replace_status,
    read_provider_status,
    require_analysis_lane_control_status_board,
    require_analysis_lane_hold_status_board,
    require_analysis_lane_status_board,
    require_analysis_lane_terminal_status_board,
)


_CONTROL_STATUS_PORTS = (
    "set_attempt_observation_available",
    "set_analysis_available",
)
_TERMINAL_STATUS_PORTS = ("set_terminal_redelivery",)
_LANE_STATUS_PORTS = (
    *_CONTROL_STATUS_PORTS,
    *_TERMINAL_STATUS_PORTS,
    "set_processor_ready",
    "set_feed_available",
    "revalidate_processor_after_terminal",
    "set_hold",
    "clear_interpreter_hold",
    "publish_fatal",
)


class ProviderStatusTests(unittest.TestCase):
    def test_rejected_hello_is_degraded_only_when_execution_is_ready(self) -> None:
        board = _ready_status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_hello_rejected(True)
            self.assertEqual(publish.call_args.args[1], "degraded:hello")
            board.set_feed_available("e01", False)
            self.assertEqual(publish.call_args.args[1], "unready:server_a")
            board.set_feed_available("e01", True)
            self.assertEqual(publish.call_args.args[1], "degraded:hello")
            board.set_hello_rejected(False)
            self.assertEqual(publish.call_args.args[1], "ready")
            board.set_hello_rejected(True)
            board.set_hold(implementation_ref="e01", status=ProviderHoldStatus.FEED_CAPACITY)
            self.assertEqual(publish.call_args.args[1], "unready:feed_capacity")
            board.publish_fatal()
            self.assertEqual(publish.call_args.args[1], "unready:fatal")
            board.publish_stopping()
            self.assertEqual(publish.call_args.args[1], "stopping")

    def test_control_status_validator_accepts_minimal_exact_board(self) -> None:
        board = SimpleNamespace(
            **{
                name: Mock()
                for name in (*_CONTROL_STATUS_PORTS, *_TERMINAL_STATUS_PORTS)
            }
        )

        self.assertIs(require_analysis_lane_control_status_board(board), board)
        for port in _CONTROL_STATUS_PORTS:
            getattr(board, port).assert_not_called()

    def test_control_status_validator_rejects_each_invalid_port(self) -> None:
        for port in _CONTROL_STATUS_PORTS:
            for invalid in (None, object()):
                with self.subTest(port=port, invalid=invalid):
                    ports = {name: Mock() for name in _CONTROL_STATUS_PORTS}
                    if invalid is None:
                        del ports[port]
                    else:
                        ports[port] = invalid
                    with self.assertRaises(TypeError):
                        require_analysis_lane_control_status_board(
                            SimpleNamespace(**ports)
                        )

    def test_complete_validator_delegates_to_control_validator(self) -> None:
        board = SimpleNamespace(
            stop_event=asyncio.Event(),
            **{name: Mock() for name in _LANE_STATUS_PORTS},
        )
        with patch(
            "magnet_provider.provider_status.require_analysis_lane_control_status_board",
            wraps=require_analysis_lane_control_status_board,
        ) as validate_control:
            self.assertIs(require_analysis_lane_status_board(board), board)
        validate_control.assert_called_once_with(board)

    def test_terminal_status_validator_accepts_only_terminal_publication(self) -> None:
        board = SimpleNamespace(set_terminal_redelivery=Mock())
        self.assertIs(require_analysis_lane_terminal_status_board(board), board)
        board.set_terminal_redelivery.assert_not_called()

    def test_control_composes_terminal_status_validator(self) -> None:
        control = SimpleNamespace(
            set_terminal_redelivery=Mock(),
            set_attempt_observation_available=Mock(),
            set_analysis_available=Mock(),
        )
        with patch(
            "magnet_provider.provider_status.require_analysis_lane_terminal_status_board",
            wraps=require_analysis_lane_terminal_status_board,
        ) as validate_terminal:
            require_analysis_lane_control_status_board(control)
        validate_terminal.assert_called_once_with(control)

    def test_hold_status_validator_accepts_minimal_exact_board(self) -> None:
        board = SimpleNamespace(stop_event=asyncio.Event(), set_hold=Mock())

        self.assertIs(require_analysis_lane_hold_status_board(board), board)
        board.set_hold.assert_not_called()

    def test_hold_status_validator_rejects_each_invalid_port(self) -> None:
        for stop_event in (None, object()):
            with self.subTest(stop_event=stop_event):
                with self.assertRaises(TypeError):
                    require_analysis_lane_hold_status_board(
                        SimpleNamespace(stop_event=stop_event, set_hold=Mock())
                    )
        for set_hold in (None, object()):
            with self.subTest(set_hold=set_hold):
                with self.assertRaises(TypeError):
                    require_analysis_lane_hold_status_board(
                        SimpleNamespace(stop_event=asyncio.Event(), set_hold=set_hold)
                    )

    def test_hold_only_board_is_not_a_complete_lane_board(self) -> None:
        board = SimpleNamespace(stop_event=asyncio.Event(), set_hold=Mock())

        with self.assertRaises(TypeError):
            require_analysis_lane_status_board(board)

    def test_narrow_board_is_not_a_complete_lane_board(self) -> None:
        board = SimpleNamespace(**{name: Mock() for name in _CONTROL_STATUS_PORTS})

        with self.assertRaises(TypeError):
            require_analysis_lane_status_board(board)

    def test_concrete_status_board_satisfies_both_validators(self) -> None:
        board = _status_board()

        self.assertIs(require_analysis_lane_control_status_board(board), board)
        self.assertIs(require_analysis_lane_status_board(board), board)

    def test_status_board_has_owner_identity_and_focused_representation(self) -> None:
        stop_event = asyncio.Event()
        first = ProviderStatusBoard(Path("/unused"), ("e01",), stop_event)
        second = ProviderStatusBoard(Path("/unused"), ("e01",), stop_event)

        self.assertNotEqual(first, second)
        rendered = repr(first)
        self.assertIn("/unused", rendered)
        self.assertIn("implementation_refs=('e01',)", rendered)
        for operational_state in (
            "stop_event",
            "_last_status",
            "_fatal",
            "_stopping",
            "_facts",
        ):
            with self.subTest(operational_state=operational_state):
                self.assertNotIn(operational_state, rendered)
        with patch("magnet_provider.provider_status._replace_status"):
            first.set_processor_ready("e01", False)
        self.assertEqual(repr(first), rendered)

    def test_hold_status_vocabulary_is_closed(self) -> None:
        self.assertEqual(
            [(status.name, status.value) for status in ProviderHoldStatus],
            [
                ("FEED_CAPACITY", "unready:feed_capacity"),
                ("INTERPRETER_RETIREMENT", "unready:interpreter_retirement"),
            ],
        )

    def test_lane_status_validator_returns_exact_board_without_effects(self) -> None:
        ports = {name: Mock() for name in _LANE_STATUS_PORTS}
        board = SimpleNamespace(stop_event=asyncio.Event(), **ports)

        self.assertIs(require_analysis_lane_status_board(board), board)
        for port in ports.values():
            port.assert_not_called()

    def test_lane_status_validator_rejects_each_invalid_port(self) -> None:
        for port in _LANE_STATUS_PORTS:
            for invalid in (None, object()):
                with self.subTest(port=port, invalid=invalid):
                    ports = {name: Mock() for name in _LANE_STATUS_PORTS}
                    if invalid is None:
                        del ports[port]
                    else:
                        ports[port] = invalid
                    board = SimpleNamespace(stop_event=asyncio.Event(), **ports)
                    with self.assertRaises(TypeError):
                        require_analysis_lane_status_board(board)

    def test_lane_status_validator_requires_an_asyncio_stop_event(self) -> None:
        board = SimpleNamespace(
            stop_event=object(),
            **{name: Mock() for name in _LANE_STATUS_PORTS},
        )

        with self.assertRaises(TypeError):
            require_analysis_lane_status_board(board)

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
                status=ProviderHoldStatus.FEED_CAPACITY,
            )
            board.publish_fatal()
            board.publish_stopping()

        self.assertEqual(
            [item.args[1] for item in publish.call_args_list],
            [
                "unready:terminal_redelivery",
                "unready:feed_capacity",
                "unready:fatal",
                "stopping",
            ],
        )

    def test_status_board_requires_the_owned_hold_enum(self) -> None:
        class ForeignHoldStatus(StrEnum):
            FEED_CAPACITY = "unready:feed_capacity"

        board = _ready_status_board()
        for status in ("unready:feed_capacity", ForeignHoldStatus.FEED_CAPACITY):
            with self.subTest(status=status), self.assertRaises(TypeError):
                board.set_hold(implementation_ref="e01", status=status)

    def test_each_hold_status_projects_its_exact_bytes(self) -> None:
        for status in ProviderHoldStatus:
            board = _ready_status_board()
            with self.subTest(status=status), patch(
                "magnet_provider.provider_status._replace_status"
            ) as publish:
                board.set_hold(implementation_ref="e01", status=status)
            publish.assert_called_once_with(Path("/unused"), status.value)

    def test_interpreter_hold_requires_its_original_owner_to_clear(self) -> None:
        board = _ready_status_board()
        with patch("magnet_provider.provider_status._replace_status") as publish:
            board.set_hold(
                implementation_ref="e01",
                status=ProviderHoldStatus.INTERPRETER_RETIREMENT,
            )
            board.clear_interpreter_hold("e01")
            with self.assertRaisesRegex(RuntimeError, "does not own"):
                board.clear_interpreter_hold("e01")
            board.set_hold(
                implementation_ref="e01",
                status=ProviderHoldStatus.FEED_CAPACITY,
            )
            with self.assertRaisesRegex(RuntimeError, "does not own"):
                board.clear_interpreter_hold("e01")

        self.assertEqual([call.args[1] for call in publish.call_args_list],
                         ["unready:interpreter_retirement", "ready", "unready:feed_capacity"])

    def test_sibling_readiness_does_not_hide_interpreter_hold(self) -> None:
        board = ProviderStatusBoard(Path("/unused"), ("faulted", "healthy"), asyncio.Event())
        with patch("magnet_provider.provider_status._replace_status") as publish:
            for implementation in ("faulted", "healthy"):
                board.set_processor_ready(implementation, True)
                board.set_feed_available(implementation, True)
            board.set_hold(
                implementation_ref="faulted",
                status=ProviderHoldStatus.INTERPRETER_RETIREMENT,
            )
            board.revalidate_processor_after_terminal("healthy")
            self.assertEqual(publish.call_args.args[1], "unready:interpreter_retirement")
            board.clear_interpreter_hold("faulted")
            self.assertEqual(publish.call_args.args[1], "unready:processor")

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
