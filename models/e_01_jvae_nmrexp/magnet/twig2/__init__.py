"""
Explicit queue-based logging and progress for multiprocessing experiments.

`twig2` is intentionally small:
- no import side effects
- no env discovery
- no stdout/stderr hijacking
- explicit host session and explicit worker configuration
"""

from .events import DoneStatus, ListenerStop, ProgressEvent
from .formatters import TwigFormatter, LineFormatter, default_console_formatter, default_file_formatter, want_color, want_emoji
from .progress import ProgressBoard, ProgressReporter
from .session import HostSession, QueueLogHandler, configure_worker, get_logger, install_queue_logging

__all__ = [
    "DoneStatus",
    "ListenerStop",
    "ProgressEvent",
    "LineFormatter",
    "TwigFormatter",
    "default_console_formatter",
    "default_file_formatter",
    "want_color",
    "want_emoji",
    "ProgressBoard",
    "ProgressReporter",
    "HostSession",
    "QueueLogHandler",
    "install_queue_logging",
    "configure_worker",
    "get_logger",
]
