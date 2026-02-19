from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from kfactory.backends.claude_cli import (
    ClaudeCliBackend,
    _looks_rate_limited,
)


class RateLimitDetectionTests(unittest.TestCase):
    def test_detects_rate_limit_phrases(self) -> None:
        self.assertTrue(_looks_rate_limited("Error: rate limit exceeded"))
        self.assertTrue(_looks_rate_limited("Too Many Requests"))
        self.assertTrue(_looks_rate_limited("quota exceeded, try later"))
        self.assertTrue(_looks_rate_limited("service overloaded"))
        self.assertTrue(_looks_rate_limited("resets at 2025-01-01T00:00:00Z"))
        self.assertTrue(_looks_rate_limited("please try again later"))

    def test_no_false_positive_on_normal_text(self) -> None:
        self.assertFalse(_looks_rate_limited("Optimization complete."))
        self.assertFalse(_looks_rate_limited("cycles=1234.0, correct=true"))
        self.assertFalse(_looks_rate_limited(""))


class JsonResponseParsingTests(unittest.TestCase):
    def test_parses_simple_json_object(self) -> None:
        blob = json.dumps({
            "result": "```python\nprint('hello')\n```",
            "is_error": False,
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "num_turns": 3,
        })
        parsed = ClaudeCliBackend._parse_json_response(blob)
        self.assertEqual(parsed["result"], "```python\nprint('hello')\n```")
        self.assertFalse(parsed["is_error"])
        self.assertEqual(parsed["usage"]["input_tokens"], 100)

    def test_parses_json_with_preamble(self) -> None:
        raw = "WARNING: something\n" + json.dumps({"result": "ok", "is_error": False})
        parsed = ClaudeCliBackend._parse_json_response(raw)
        self.assertEqual(parsed["result"], "ok")

    def test_parses_streaming_list(self) -> None:
        data = json.dumps([
            {"type": "message", "content": "thinking..."},
            {"type": "result", "result": "final answer", "is_error": False},
        ])
        parsed = ClaudeCliBackend._parse_json_response(data)
        self.assertEqual(parsed["type"], "result")
        self.assertEqual(parsed["result"], "final answer")

    def test_returns_empty_dict_for_empty_input(self) -> None:
        self.assertEqual(ClaudeCliBackend._parse_json_response(""), {})
        self.assertEqual(ClaudeCliBackend._parse_json_response(None), {})

    def test_returns_empty_dict_for_unparseable(self) -> None:
        self.assertEqual(ClaudeCliBackend._parse_json_response("not json at all"), {})


class CommandConstructionTests(unittest.TestCase):
    """Verify that the backend builds the correct CLI command."""

    def test_basic_command_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = ClaudeCliBackend(
                logs_dir=Path(tmpdir),
                model="opus",
                max_turns=100,
                allowed_tools="Read,Bash",
            )
            # Patch run_cli to capture the command without executing.
            captured: dict = {}

            def fake_run_cli(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["kwargs"] = kwargs

                class _FakeResult:
                    returncode = 0
                    stdout = json.dumps({"result": "done", "is_error": False})
                    stderr = ""
                    timed_out = False

                return _FakeResult()

            with patch("kfactory.backends.claude_cli.run_cli", side_effect=fake_run_cli):
                backend.run("hello", cwd=Path(tmpdir), timeout_s=60, system_prompt="be helpful")

            cmd = captured["cmd"]
            self.assertEqual(cmd[0], "claude")
            self.assertIn("-p", cmd)
            self.assertIn("--verbose", cmd)
            self.assertIn("--output-format", cmd)
            self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
            self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
            self.assertEqual(cmd[cmd.index("--max-turns") + 1], "100")
            self.assertIn("--allowedTools", cmd)
            self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read,Bash")
            self.assertIn("--append-system-prompt", cmd)
            self.assertEqual(cmd[cmd.index("--append-system-prompt") + 1], "be helpful")
            self.assertIn("--debug-file", cmd)

    def test_no_system_prompt_flag_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = ClaudeCliBackend(logs_dir=Path(tmpdir))
            captured: dict = {}

            def fake_run_cli(cmd, **kwargs):
                captured["cmd"] = cmd

                class _FakeResult:
                    returncode = 0
                    stdout = json.dumps({"result": "ok", "is_error": False})
                    stderr = ""
                    timed_out = False

                return _FakeResult()

            with patch("kfactory.backends.claude_cli.run_cli", side_effect=fake_run_cli):
                backend.run("hello", cwd=Path(tmpdir), timeout_s=60, system_prompt="")

            self.assertNotIn("--append-system-prompt", captured["cmd"])

    def test_prompt_delivered_via_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = ClaudeCliBackend(logs_dir=Path(tmpdir))
            captured: dict = {}

            def fake_run_cli(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["input_text"] = kwargs.get("input_text")

                class _FakeResult:
                    returncode = 0
                    stdout = json.dumps({"result": "ok", "is_error": False})
                    stderr = ""
                    timed_out = False

                return _FakeResult()

            with patch("kfactory.backends.claude_cli.run_cli", side_effect=fake_run_cli):
                backend.run("my big prompt", cwd=Path(tmpdir), timeout_s=60)

            # Prompt must NOT be in the command args.
            self.assertNotIn("my big prompt", captured["cmd"])
            # Prompt must be passed via input_text.
            self.assertEqual(captured["input_text"], "my big prompt")


class RunResultTests(unittest.TestCase):
    """End-to-end result handling (with mocked subprocess)."""

    def _make_backend(self, tmpdir: str) -> ClaudeCliBackend:
        return ClaudeCliBackend(logs_dir=Path(tmpdir))

    def _fake_cli(self, stdout: str = "", stderr: str = "", rc: int = 0, timed_out: bool = False):
        def _run(cmd, **kwargs):
            class _R:
                returncode = rc
                pass
            _R.stdout = stdout
            _R.stderr = stderr
            _R.timed_out = timed_out
            return _R()
        return _run

    def test_success_with_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "<TITLE>Opt</TITLE>\n<code>\nprint(1)\n</code>",
                "is_error": False,
                "usage": {"input_tokens": 10, "output_tokens": 20},
                "num_turns": 2,
            })
            with patch("kfactory.backends.claude_cli.run_cli", side_effect=self._fake_cli(stdout=resp)):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertTrue(result.ok)
            self.assertEqual(result.backend_name, "claude")
            self.assertIn("print(1)", result.extracted_code)
            self.assertEqual(result.metadata["session_id"][:7], "claude-")
            self.assertEqual(result.metadata["input_tokens"], 10)
            self.assertEqual(result.metadata["output_tokens"], 20)
            self.assertEqual(result.metadata["num_turns"], 2)

    def test_timeout_with_partial_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "<code>\ndef f(): pass\n</code>",
                "is_error": False,
            })
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp, timed_out=True)):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertTrue(result.ok)
            self.assertIn("def f(): pass", result.extracted_code)
            self.assertEqual(result.metadata["recovered_from_partial"], "timeout")

    def test_timeout_no_output_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout="", timed_out=True)):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertFalse(result.ok)
            self.assertIn("timed out", result.error)

    def test_nonzero_exit_with_partial_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "```python\nprint('recovered')\n```",
                "is_error": True,
            })
            # Simulate enough elapsed wall-clock time for partial recovery to
            # be accepted (must exceed MIN_PARTIAL_RECOVERY_SECONDS).
            _call_count = 0
            _real_monotonic = time.monotonic

            def _advancing_monotonic():
                nonlocal _call_count
                _call_count += 1
                return _real_monotonic() + (60.0 if _call_count > 1 else 0.0)

            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp, rc=1, stderr="exit error")), \
                 patch("kfactory.backends.claude_cli.time") as mock_time:
                mock_time.time = time.time
                mock_time.monotonic = _advancing_monotonic
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertTrue(result.ok)
            self.assertIn("recovered", result.extracted_code)
            self.assertEqual(result.metadata["recovered_from_partial"], "nonzero_exit")

    def test_nonzero_exit_fast_failure_not_recovered(self) -> None:
        """A non-zero exit completing in < MIN_PARTIAL_RECOVERY_SECONDS should NOT be ok."""
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "```python\nprint('recovered')\n```",
                "is_error": True,
            })
            # No time advancement → elapsed ≈ 0s → below threshold.
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp, rc=1, stderr="exit error")):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertFalse(result.ok)

    def test_nonzero_exit_rate_limited_in_stderr(self) -> None:
        """Rate-limit phrases in stderr should produce ok=False even with output."""
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "```python\nprint('recovered')\n```",
                "is_error": False,
            })
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp, rc=1, stderr="rate limit exceeded")):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertFalse(result.ok)
            self.assertTrue(result.metadata.get("rate_limited"))

    def test_nonzero_exit_no_output_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout="", rc=1, stderr="crash")):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertFalse(result.ok)
            self.assertIn("crash", result.error)

    def test_rate_limit_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "Rate limit exceeded. Resets at 2025-06-01T00:00:00Z.",
                "is_error": True,
            })
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp)):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertFalse(result.ok)
            self.assertIn("rate limited", result.error)
            self.assertTrue(result.metadata.get("rate_limited"))

    def test_empty_result_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({"result": "", "is_error": False})
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp)):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            self.assertFalse(result.ok)
            self.assertIn("no result text", result.error)

    def test_is_error_with_extracted_code_still_succeeds(self) -> None:
        """When is_error=True but there IS extractable code, treat as success."""
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = self._make_backend(tmpdir)
            resp = json.dumps({
                "result": "Error occurred but here's code:\n```python\nx = 1\n```",
                "is_error": True,
            })
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=self._fake_cli(stdout=resp)):
                result = backend.run("optimize", cwd=Path(tmpdir), timeout_s=60)

            # is_error + extracted code → treated as success.
            self.assertTrue(result.ok)
            self.assertIn("x = 1", result.extracted_code)


class MetadataTests(unittest.TestCase):
    def test_metadata_contains_session_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = ClaudeCliBackend(logs_dir=Path(tmpdir))
            resp = json.dumps({"result": "ok", "is_error": False})
            with patch("kfactory.backends.claude_cli.run_cli",
                        side_effect=lambda cmd, **kw: type("R", (), {
                            "returncode": 0, "stdout": resp, "stderr": "", "timed_out": False,
                        })()):
                result = backend.run("hi", cwd=Path(tmpdir), timeout_s=10)

            self.assertIn("session_id", result.metadata)
            self.assertIn("debug_log", result.metadata)
            self.assertIn("stdout_log", result.metadata)
            self.assertIn("stderr_log", result.metadata)
            self.assertTrue(result.metadata["session_id"].startswith("claude-"))


if __name__ == "__main__":
    unittest.main()
