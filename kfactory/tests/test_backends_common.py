from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

from kfactory.backends.common import run_cli


class RunCliTests(unittest.TestCase):
    def test_run_cli_can_early_exit_after_completion_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            start = time.monotonic()
            result = run_cli(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys,time; "
                        "print('{\"type\":\"turn.completed\"}', flush=True); "
                        "time.sleep(10)"
                    ),
                ],
                cwd=Path(tmpdir),
                timeout_seconds=30,
                early_exit_markers=['"type":"turn.completed"'],
                early_exit_grace_seconds=0.5,
            )
            elapsed = time.monotonic() - start

        self.assertFalse(result.timed_out)
        self.assertLess(elapsed, 5.0)
        self.assertIn('"type":"turn.completed"', result.stdout)

    def test_run_cli_early_exit_marker_tolerates_spacing_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            start = time.monotonic()
            result = run_cli(
                [
                    sys.executable,
                    "-c",
                    (
                        "import time; "
                        "print('{\"type\": \"turn.completed\"}', flush=True); "
                        "time.sleep(10)"
                    ),
                ],
                cwd=Path(tmpdir),
                timeout_seconds=30,
                early_exit_markers=["turn.completed"],
                early_exit_grace_seconds=0.5,
            )
            elapsed = time.monotonic() - start

        self.assertFalse(result.timed_out)
        self.assertLess(elapsed, 5.0)
        self.assertIn("turn.completed", result.stdout)

    def test_run_cli_timeout_not_blocked_by_stdin_backpressure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            start = time.monotonic()
            result = run_cli(
                [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(10)",
                ],
                cwd=Path(tmpdir),
                timeout_seconds=1,
                input_text="x" * 10_000_000,
            )
            elapsed = time.monotonic() - start

        self.assertTrue(result.timed_out)
        self.assertLess(elapsed, 6.0)

if __name__ == "__main__":
    unittest.main()
