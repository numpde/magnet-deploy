from __future__ import annotations

import datetime as dt
import logging
import os
import sys
import threading
from typing import TextIO

_RESET = "\033[0m"
_LEVEL_COLORS = {
    "DEBUG": "\033[36m",
    "INFO": "\033[32m",
    "WARNING": "\033[33m",
    "ERROR": "\033[31m",
    "CRITICAL": "\033[35m",
}

_TWIG_COLORS_HI = {
    "asctime": "\033[1;36m",
    "name": "\033[1;32m",
    "module": "\033[1;34m",
    "levelname": {
        "D": "\033[0;32m",
        "I": "\033[1;32m",
        "W": "\033[1;33m",
        "E": "\033[0;31m",
        "C": "\033[1;31m",
    },
    "message": "\033[1;37m",
    "dim": "\033[0;37m",
    "reset": "\033[0m",
}

_TWIG_COLORS_LO = {
    "asctime": "\033[0;37m",
    "name": "\033[0;37m",
    "module": "\033[0;37m",
    "levelname": {
        "D": "\033[0;90m",
        "I": "\033[0;32m",
        "W": "\033[0;33m",
        "E": "\033[0;31m",
        "C": "\033[0;35m",
    },
    "message": "\033[0;37m",
    "dim": "\033[0;37m",
    "reset": "\033[0m",
}

_TWIG_LEVEL_ABBR = {"DEBUG": "D", "INFO": "I", "WARNING": "W", "ERROR": "E", "CRITICAL": "C"}
_TWIG_LEVEL_EMOJI = {"D": "🐛", "I": "💬", "W": "🚧", "E": "❌", "C": "🚨"}


def want_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False

    if os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE") == "1":
        return True

    isatty = getattr(stream, "isatty", None)
    if callable(isatty):
        try:
            return bool(isatty())
        except Exception:
            return False

    return False


def want_emoji() -> bool:
    return os.environ.get("NO_EMOJI") is None


class LineFormatter(logging.Formatter):
    def __init__(
        self,
        *,
        color: bool = False,
        show_process: bool = True,
        utc: bool = True,
    ) -> None:
        super().__init__()
        self._color = bool(color)
        self._show_process = bool(show_process)
        self._utc = bool(utc)

    def format(self, record: logging.LogRecord) -> str:
        if self._utc:
            when = dt.datetime.fromtimestamp(record.created, tz=dt.timezone.utc)
            ts = when.isoformat(timespec="seconds").replace("+00:00", "Z")
        else:
            when = dt.datetime.fromtimestamp(record.created)
            ts = when.isoformat(timespec="seconds")

        level = record.levelname.upper()
        if self._color and level in _LEVEL_COLORS:
            level_text = f"{_LEVEL_COLORS[level]}{level}{_RESET}"
        else:
            level_text = level

        parts = [ts, level_text]
        if self._show_process:
            parts.append(f"[{record.processName}#{record.process}]")
        parts.append(f"[{record.name}]")

        line = " ".join(parts) + f" {record.getMessage()}"

        exc_text = getattr(record, "exc_text", None)
        if not exc_text and record.exc_info:
            exc_text = self.formatException(record.exc_info)

        if exc_text:
            line += "\n" + exc_text

        stack_text = getattr(record, "_twig2_stack_text", None)
        if stack_text:
            line += "\n" + stack_text

        return line


class TwigFormatter(logging.Formatter):
    """Old twig-style console formatter, ported for explicit opt-in in twig2."""

    def __init__(
        self,
        *,
        hi: bool = True,
        color: bool = True,
        emoji: bool = True,
        show_process: bool = False,
    ) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._last_date: str | None = None
        self._last_hms: tuple[int | None, int | None, int | None] = (None, None, None)
        self._last_name_mod: tuple[str | None, str | None] = (None, None)
        self._emoji = bool(emoji)
        self._show_process = bool(show_process)

        if not color:
            self.COL = {
                "asctime": "",
                "name": "",
                "module": "",
                "message": "",
                "dim": "",
                "reset": "",
                "levelname": {k: "" for k in _TWIG_COLORS_HI["levelname"]},
            }
        else:
            self.COL = _TWIG_COLORS_HI if hi else _TWIG_COLORS_LO

    def format(self, record: logging.LogRecord) -> str:
        with self._lock:
            utc_dt = dt.datetime.fromtimestamp(record.created, tz=dt.timezone.utc)
            date_str = utc_dt.strftime("%Y-%m-%d")
            date_line = ""

            if self._last_date != date_str:
                self._last_date = date_str
                local_dt = utc_dt.astimezone()
                off = local_dt.utcoffset() or dt.timedelta()
                total = int(off.total_seconds())
                sign = "+" if total >= 0 else "-"
                hh = abs(total) // 3600
                mm = (abs(total) % 3600) // 60
                date_line = (
                    f"{self.COL['asctime']}Logs for {date_str} (UTC). "
                    f"System time is UTC{sign}{hh:02}:{mm:02}.{self.COL['reset']}\n"
                )

            (h, m, s) = (utc_dt.hour, utc_dt.minute, utc_dt.second)
            (lh, lm, ls) = self._last_hms

            if h != lh:
                lo, hi = "", f"{h:02}:{m:02}:{s:02}"
            elif m != lm:
                lo, hi = f"{h:02}", f":{m:02}:{s:02}"
            elif s != ls:
                lo, hi = f"{h:02}:{m:02}", f":{s:02}"
            else:
                lo, hi = f"{h:02}:{m:02}:{s:02}", ""

            self._last_hms = (h, m, s)
            ts = f"{self.COL['dim']}{lo}{self.COL['reset']}{self.COL['asctime']}{hi}{self.COL['reset']}"

            mod_path = getattr(record, "pathname", "") or ""
            parent = os.path.basename(os.path.dirname(mod_path))
            mod = os.path.splitext(os.path.basename(mod_path))[0]
            pretty_mod = f"{parent}/{mod}" if parent else mod
            name_mod = (record.name, pretty_mod)

            if name_mod == self._last_name_mod:
                nm = f"{self.COL['dim']}[{record.name}/{pretty_mod}]{self.COL['reset']}"
            else:
                nm = (
                    f"[{self.COL['name']}{record.name}{self.COL['reset']}/"
                    f"{self.COL['module']}{pretty_mod}{self.COL['reset']}]"
                )
                self._last_name_mod = name_mod

            proc_tag = ""
            if self._show_process:
                pname = getattr(record, "processName", "MainProcess")
                pid = getattr(record, "process", os.getpid())
                proc_tag = f" {self.COL['dim']}[proc:{pname}#{pid}]{self.COL['reset']}"

            abbr = _TWIG_LEVEL_ABBR.get(record.levelname, record.levelname[:1].upper())
            level_emoji = _TWIG_LEVEL_EMOJI.get(abbr, "") if self._emoji else ""
            msg_color = self.COL["levelname"].get(abbr, self.COL["reset"])
            line = f"{date_line}{ts} {level_emoji} {msg_color}{record.getMessage()}{self.COL['reset']} {nm}{proc_tag}"

            exc_text = getattr(record, "exc_text", None)
            if not exc_text and record.exc_info:
                exc_text = self.formatException(record.exc_info)

            if exc_text:
                line += "\n" + exc_text

            stack_text = getattr(record, "_twig2_stack_text", None)
            if stack_text:
                line += "\n" + stack_text

            return line


def default_console_formatter(
    stream: TextIO | None = None,
    *,
    style: str = "line",
) -> logging.Formatter:
    real_stream = sys.stderr if stream is None else stream
    match style:
        case "line":
            return LineFormatter(color=want_color(real_stream), show_process=True, utc=True)
        case "twig":
            return TwigFormatter(color=want_color(real_stream), emoji=want_emoji(), show_process=True)
        case _:
            raise ValueError(f"Unsupported console formatter style: {style!r}")


def default_file_formatter() -> LineFormatter:
    return LineFormatter(color=False, show_process=True, utc=True)
