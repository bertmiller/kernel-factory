from __future__ import annotations

import logging
import os
import re
import sys
from typing import TextIO

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_RED = "\x1b[31m"
_GREEN = "\x1b[32m"
_YELLOW = "\x1b[33m"
_BLUE = "\x1b[34m"
_MAGENTA = "\x1b[35m"
_CYAN = "\x1b[36m"


def _supports_color(stream: TextIO) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("CLICOLOR") == "0":
        return False
    if os.environ.get("TERM", "").lower() == "dumb":
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return bool(getattr(stream, "isatty", lambda: False)())


def _paint(text: str, *codes: str) -> str:
    if not text:
        return text
    return "".join(codes) + text + _RESET


class HarnessLogFormatter(logging.Formatter):
    _EVENT_RE = re.compile(r"^(?P<event>[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+)\b")
    _KV_RE = re.compile(r"\b([a-z_]+)=([^\s]+)")

    def __init__(self, *, use_color: bool):
        super().__init__(datefmt="%H:%M:%S")
        self.use_color = use_color

    def format(self, record: logging.LogRecord) -> str:
        timestamp = f"{self.formatTime(record, self.datefmt)}.{int(record.msecs):03d}"
        level = f"{record.levelname:<7}"
        logger_name = record.name.rsplit(".", 1)[-1]
        message = record.getMessage()

        if self.use_color:
            timestamp = _paint(timestamp, _DIM)
            level = self._color_level(level, record.levelno)
            logger_name = _paint(logger_name, _DIM)
            message = self._color_message(message)

        line = f"{timestamp} {level} {logger_name:<12} | {message}"

        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        if record.stack_info:
            line += "\n" + self.formatStack(record.stack_info)
        return line

    def _color_level(self, level_text: str, levelno: int) -> str:
        if levelno >= logging.ERROR:
            return _paint(level_text, _BOLD, _RED)
        if levelno >= logging.WARNING:
            return _paint(level_text, _BOLD, _YELLOW)
        if levelno >= logging.INFO:
            return _paint(level_text, _BOLD, _CYAN)
        return _paint(level_text, _DIM)

    def _color_message(self, message: str) -> str:
        event_match = self._EVENT_RE.match(message)
        if event_match:
            event = event_match.group("event")
            color = self._event_color(event, message)
            colored_event = _paint(event, _BOLD, color)
            message = colored_event + message[event_match.end("event") :]

        def replace_kv(match: re.Match[str]) -> str:
            key = match.group(1)
            value = match.group(2)
            colored_key = _paint(f"{key}=", _DIM)
            colored_value = self._color_value(key, value)
            return colored_key + colored_value

        return self._KV_RE.sub(replace_kv, message)

    def _event_color(self, event: str, message: str) -> str:
        if event.startswith("mutate.finish"):
            if "status=rejected" in message:
                return _RED
            if "status=accepted" in message:
                return _GREEN
        if event.startswith("run.") or event.startswith("resume.") or event.startswith("init."):
            return _GREEN
        if event.startswith("mutate."):
            return _BLUE
        if event.startswith("lineage."):
            return _MAGENTA
        if event.startswith("migrate."):
            return _YELLOW
        if event.startswith("task."):
            return _RED
        return _CYAN

    def _color_value(self, key: str, value: str) -> str:
        lowered = value.lower()
        if key in {"status", "state"}:
            return self._color_status(value)
        if key in {"ok", "backend_ok", "correct", "correctness_ok"}:
            return self._color_bool(value)
        if key in {"pct", "delta"}:
            return self._color_signed_number(value)
        if key == "backend":
            return _paint(value, _CYAN)
        if key in {"run_id", "proposal_id"}:
            return _paint(value, _MAGENTA)
        if key in {"error", "reason"} and lowered not in {"", "none", "unknown"}:
            return _paint(value, _RED)
        return value

    def _color_status(self, value: str) -> str:
        lowered = value.lower()
        if lowered in {"accepted", "completed", "ok", "active", "validated"}:
            return _paint(value, _GREEN)
        if lowered in {"rejected", "failed", "error"}:
            return _paint(value, _RED)
        if lowered in {"skipped", "paused"}:
            return _paint(value, _YELLOW)
        if lowered in {"running", "started"}:
            return _paint(value, _BLUE)
        return value

    def _color_bool(self, value: str) -> str:
        lowered = value.lower()
        if lowered == "true":
            return _paint(value, _GREEN)
        if lowered == "false":
            return _paint(value, _RED)
        return value

    def _color_signed_number(self, value: str) -> str:
        # Accept values like +12.3%, -514.0, +0.00000
        match = re.match(r"([+-]?\d+(?:\.\d+)?)", value)
        if match is None:
            return value
        try:
            numeric = float(match.group(1))
        except ValueError:
            return value
        if numeric > 0:
            return _paint(value, _GREEN)
        if numeric < 0:
            return _paint(value, _RED)
        return _paint(value, _YELLOW)


def configure_logging(*, level: int = logging.INFO, stream: TextIO | None = None) -> None:
    target_stream = stream or sys.stderr
    use_color = _supports_color(target_stream)
    handler = logging.StreamHandler(target_stream)
    handler.setFormatter(HarnessLogFormatter(use_color=use_color))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
