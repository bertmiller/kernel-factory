from __future__ import annotations

import logging
import re
import unittest

from kfactory.logging_utils import HarnessLogFormatter


def _record(msg: str, *args: object, level: int = logging.INFO) -> logging.LogRecord:
    return logging.LogRecord(
        name="kfactory.runner",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=None,
    )


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


class LoggingUtilsTests(unittest.TestCase):
    def test_plain_formatter_keeps_event_kv_shape(self) -> None:
        formatter = HarnessLogFormatter(use_color=False)
        record = _record(
            "mutate.finish task_id=%s status=%s pct=%s backend=%s",
            9,
            "accepted",
            "+0.50%",
            "codex",
        )
        line = formatter.format(record)
        self.assertIn("INFO", line)
        self.assertIn("runner", line)
        self.assertIn(
            "mutate.finish task_id=9 status=accepted pct=+0.50% backend=codex",
            line,
        )
        self.assertNotIn("\x1b[", line)

    def test_color_formatter_applies_ansi_and_keeps_content(self) -> None:
        formatter = HarnessLogFormatter(use_color=True)
        record = _record(
            "mutate.finish task_id=%s status=%s pct=%s backend=%s",
            11,
            "rejected",
            "-1.25%",
            "codex",
        )
        line = formatter.format(record)
        self.assertIn("\x1b[", line)
        self.assertIn("status=", line)
        plain = _strip_ansi(line)
        self.assertIn(
            "mutate.finish task_id=11 status=rejected pct=-1.25% backend=codex",
            plain,
        )

    def test_color_formatter_highlights_boolean_fields(self) -> None:
        formatter = HarnessLogFormatter(use_color=True)
        record = _record("lineage.finish backend_ok=%s insights=%s", False, 4)
        line = formatter.format(record)
        self.assertIn("\x1b[31mFalse\x1b[0m", line)


if __name__ == "__main__":
    unittest.main()
