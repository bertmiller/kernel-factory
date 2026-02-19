from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kfactory.backends.codex_cli import CodexCliBackend


class CommandConstructionTests(unittest.TestCase):
    def test_includes_requested_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = CodexCliBackend(logs_dir=Path(tmpdir))
            captured: dict = {}

            def fake_run_cli(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["kwargs"] = kwargs

                class _FakeResult:
                    returncode = 0
                    stdout = json.dumps({"payload": {"type": "message", "role": "assistant", "content": "ok"}})
                    stderr = ""
                    timed_out = False

                return _FakeResult()

            with patch("kfactory.backends.codex_cli.run_cli", side_effect=fake_run_cli):
                backend.run(
                    "hello",
                    cwd=Path(tmpdir),
                    timeout_s=60,
                    model="gpt-5.3-codex-spark",
                )

            cmd = captured["cmd"]
            self.assertEqual(cmd[0], "codex")
            self.assertIn("--model", cmd)
            self.assertEqual(cmd[cmd.index("--model") + 1], "gpt-5.3-codex-spark")
            self.assertIn("--full-auto", cmd)

    def test_model_from_backend_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = CodexCliBackend(logs_dir=Path(tmpdir), model="gpt-5.3-codex-spark")
            captured: dict = {}

            def fake_run_cli(cmd, **kwargs):
                captured["cmd"] = cmd

                class _FakeResult:
                    returncode = 0
                    stdout = json.dumps({"payload": {"type": "message", "role": "assistant", "content": "ok"}})
                    stderr = ""
                    timed_out = False

                return _FakeResult()

            with patch("kfactory.backends.codex_cli.run_cli", side_effect=fake_run_cli):
                result = backend.run(
                    "hello",
                    cwd=Path(tmpdir),
                    timeout_s=60,
                )

            self.assertTrue(result.ok)
            self.assertEqual(captured["cmd"][captured["cmd"].index("--model") + 1], "gpt-5.3-codex-spark")


class ResultMetadataTests(unittest.TestCase):
    def test_fallback_on_unsupported_model_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = CodexCliBackend(logs_dir=Path(tmpdir))
            calls: list[list[str]] = []

            def fake_run_cli(cmd, **kwargs):
                calls.append(cmd)

                if len(calls) == 1:
                    class _First:
                        returncode = 2
                        stdout = ""
                        stderr = "error: unrecognized arguments: --model"
                        timed_out = False

                    return _First()

                class _Second:
                    returncode = 0
                    stdout = json.dumps({"payload": {"type": "message", "role": "assistant", "content": "```python\\nprint(1)\\n```"}})
                    stderr = ""
                    timed_out = False

                return _Second()

        with patch("kfactory.backends.codex_cli.run_cli", side_effect=fake_run_cli):
            result = backend.run(
                "hello",
                cwd=Path(tmpdir),
                timeout_s=60,
                model="gpt-5.3-codex-spark",
            )

        self.assertEqual(len(calls), 2)
        self.assertIn("--model", calls[0])
        self.assertNotIn("--model", calls[1])
        self.assertTrue(result.ok)
        self.assertEqual(result.metadata.get("model_fallback"), "unsupported")
        self.assertEqual(result.metadata.get("requested_model"), "gpt-5.3-codex-spark")

    def test_no_fallback_on_other_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = CodexCliBackend(logs_dir=Path(tmpdir))

            def fake_run_cli(cmd, **kwargs):
                class _Failed:
                    returncode = 1
                    stdout = ""
                    stderr = "server panic"
                    timed_out = False

                return _Failed()

            with patch("kfactory.backends.codex_cli.run_cli", side_effect=fake_run_cli) as mocked:
                result = backend.run("hello", cwd=Path(tmpdir), timeout_s=60)

            self.assertEqual(mocked.call_count, 1)
            self.assertFalse(result.ok)
            self.assertIn("server panic", result.error)


if __name__ == "__main__":
    unittest.main()
