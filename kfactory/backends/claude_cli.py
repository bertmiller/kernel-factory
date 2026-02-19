from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

from ..models import AgentRunResult
from .common import extract_code_from_response, run_cli

logger = logging.getLogger(__name__)

# Phrases that indicate the backend is rate-limited rather than returning a
# genuine error.  Checked case-insensitively against the response text.
_RATE_LIMIT_PHRASES = [
    "rate limit",
    "rate_limit",
    "too many requests",
    "quota exceeded",
    "overloaded",
    "resets at",
    "try again later",
]


def _looks_rate_limited(text: str) -> bool:
    """Return *True* if *text* contains a rate-limit indicator."""
    lowered = text.lower()
    return any(phrase in lowered for phrase in _RATE_LIMIT_PHRASES)


class ClaudeCliBackend:
    """Agentic Claude Code CLI backend for evolutionary optimisation.

    Unlike the previous plan-mode wrapper, this backend runs Claude with full
    tool access (Read, Write, Edit, Grep, Glob, Bash) so it can iteratively
    modify and evaluate code inside the worktree — matching the workflow the
    optimise prompts expect.

    Key features compared to the old implementation:
    * **Agentic execution** via ``--allowedTools`` instead of ``--permission-mode plan``.
    * **JSON structured output** (``--output-format json``) for reliable parsing.
    * **Stdin prompt delivery** to avoid OS ``ARG_MAX`` limits on large prompts.
    * **Partial-output recovery** on timeout or non-zero exit.
    * **Rate-limit detection** so the harness can back off / fall back.
    * **Session logging & metadata** on par with the Codex backend.
    """

    name = "claude"

    def __init__(
        self,
        *,
        logs_dir: Path | None = None,
        model: str = "sonnet",
        reasoning: str | None = None,
        max_turns: int = 250,
        allowed_tools: str = "Read,Write,Edit,Grep,Glob,Bash",
    ):
        self.logs_dir = logs_dir or (Path.cwd() / "claude_logs")
        self.model = model
        self.reasoning = reasoning
        self.max_turns = max_turns
        self.allowed_tools = allowed_tools
        self.logs_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # JSON response helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_json_response(stdout: str) -> dict[str, Any]:
        """Parse the output from ``claude --output-format stream-json``.

        stream-json emits one JSON object per line (JSONL).  The final
        line is a ``{"type": "result", ...}`` object with the same
        fields as the old single-blob ``--output-format json`` mode.

        For backwards compatibility we also handle:
        * A single JSON object (original buffered format).
        * A JSON array wrapping streaming events.
        """
        text = (stdout or "").strip()
        if not text:
            return {}

        # Fast path: full text is a single JSON object or array.
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                for item in reversed(parsed):
                    if isinstance(item, dict) and item.get("type") == "result":
                        return item
                if parsed and isinstance(parsed[-1], dict):
                    return parsed[-1]
                return {}
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass

        # JSONL (stream-json): walk lines in reverse to find the result event.
        last_obj: dict[str, Any] | None = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                if obj.get("type") == "result":
                    return obj
                if last_obj is None:
                    last_obj = obj

        return last_obj or {}

    # ------------------------------------------------------------------
    # Core run
    # ------------------------------------------------------------------

    # Minimum wall-clock seconds for a non-zero exit to be considered a
    # legitimate partial recovery.  Anything faster is almost certainly a
    # rate-limit rejection or auth error – not useful partial work.
    MIN_PARTIAL_RECOVERY_SECONDS: float = 30.0

    @staticmethod
    def _reasoning_flag_unsupported(output: str) -> bool:
        lowered = (output or "").lower()
        markers = [
            "unrecognized arguments: -c",
            "error: unrecognized arguments: -c",
            "unknown option: -c",
            "unknown argument '-c'",
            "error: unknown option '-c'",
            "unknown setting: model_reasoning_effort",
            "invalid setting: model_reasoning_effort",
        ]
        return any(marker in lowered for marker in markers)

    def run(
        self,
        user_prompt: str,
        cwd: Path,
        timeout_s: int,
        system_prompt: str = "",
        model: str | None = None,
    ) -> AgentRunResult:
        effective_model = model or self.model
        session_id = f"claude-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        wall_start = time.monotonic()
        debug_log_path = self.logs_dir / f"session_{session_id}.log"
        stdout_path = self.logs_dir / f"session_{session_id}.stdout.json"
        stderr_path = self.logs_dir / f"session_{session_id}.stderr.log"

        # Pre-create log files so they exist even on early failure.
        for p in (stdout_path, stderr_path):
            try:
                p.write_text("")
            except Exception:
                pass

        # Update a 'latest' symlink for easy terminal monitoring:
        #   tail -f <logs_dir>/latest
        latest_link = self.logs_dir / "latest"
        try:
            if latest_link.is_symlink() or latest_link.exists():
                latest_link.unlink()
            latest_link.symlink_to(debug_log_path)
        except OSError:
            pass

        metadata: dict[str, Any] = {
            "session_id": session_id,
            "debug_log": str(debug_log_path),
            "stdout_log": str(stdout_path),
            "stderr_log": str(stderr_path),
        }

        # -p  : non-interactive print mode, reads prompt from stdin when
        #        no positional prompt arg is given.
        cmd = [
            "claude",
            "-p",
            "--verbose",
            "--output-format", "stream-json",
            "--model", effective_model,
            "--max-turns", str(self.max_turns),
            "--debug-file", str(debug_log_path),
        ]
        if self.reasoning:
            cmd.extend(["-c", f'model_reasoning_effort="{self.reasoning}"'])
        if self.allowed_tools:
            cmd.extend(["--allowedTools", self.allowed_tools])
        if system_prompt.strip():
            cmd.extend(["--append-system-prompt", system_prompt])

        # Strip ANTHROPIC_API_KEY so the CLI uses its own auth (Claude Code
        # Max / OAuth) rather than raw API-key billing.
        env_patch: dict[str, str] = {}
        if os.environ.get("ANTHROPIC_API_KEY"):
            env_patch["ANTHROPIC_API_KEY"] = ""

        res = run_cli(
            cmd,
            cwd=cwd,
            timeout_seconds=timeout_s,
            input_text=user_prompt,
            env=env_patch if env_patch else None,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
        )
        if self.reasoning and res.returncode != 0 and self._reasoning_flag_unsupported(
            " ".join([res.stdout or "", res.stderr or ""])
        ):
            cmd = [
                "claude",
                "-p",
                "--verbose",
                "--output-format", "stream-json",
                "--model", effective_model,
                "--max-turns", str(self.max_turns),
                "--debug-file", str(debug_log_path),
            ]
            if self.allowed_tools:
                cmd.extend(["--allowedTools", self.allowed_tools])
            if system_prompt.strip():
                cmd.extend(["--append-system-prompt", system_prompt])
            res = run_cli(
                cmd,
                cwd=cwd,
                timeout_seconds=timeout_s,
                input_text=user_prompt,
                env=env_patch if env_patch else None,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
            )
            metadata["reasoning_fallback"] = "unsupported"

        # ---- Parse the structured JSON response ----
        response = self._parse_json_response(res.stdout)
        raw_text = str(response.get("result", ""))
        is_error = response.get("is_error", False)
        usage = response.get("usage", {})

        metadata.update({
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "num_turns": response.get("num_turns", 0),
            "duration_ms": response.get("duration_ms", 0),
            "duration_api_ms": response.get("duration_api_ms", 0),
            "total_cost_usd": response.get("total_cost_usd", 0),
            "response_session_id": response.get("session_id", session_id),
        })

        # ---- Rate-limit detection ----
        if is_error and _looks_rate_limited(raw_text):
            metadata["rate_limited"] = True
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=raw_text,
                error=f"rate limited: {raw_text[:300]}",
                metadata=metadata,
            )

        # Extract code from response text (may also come from worktree
        # later — this handles the ``<code>`` / fenced-block contract).
        extracted = extract_code_from_response(raw_text, "python") if raw_text else None

        # ---- Timeout path (with partial recovery) ----
        if res.timed_out:
            if raw_text or extracted:
                metadata["recovered_from_partial"] = "timeout"
                logger.warning(
                    "Claude backend recovered partial output after timeout session=%s",
                    session_id,
                )
                return AgentRunResult(
                    ok=True,
                    backend_name=self.name,
                    raw_output=raw_text,
                    extracted_code=extracted,
                    metadata=metadata,
                )
            # claude -p --output-format json buffers all output until exit,
            # so a killed session produces empty stdout.  Check for a
            # checkpoint.py in the worktree — the agent may have saved
            # significant progress before being killed.
            checkpoint_path = cwd / "checkpoint.py"
            if checkpoint_path.exists():
                try:
                    checkpoint_code = checkpoint_path.read_text()
                    if checkpoint_code.strip():
                        metadata["recovered_from_partial"] = "timeout_checkpoint"
                        logger.warning(
                            "Claude backend recovered checkpoint.py after timeout session=%s",
                            session_id,
                        )
                        return AgentRunResult(
                            ok=True,
                            backend_name=self.name,
                            raw_output="",
                            extracted_code=checkpoint_code,
                            metadata=metadata,
                        )
                except Exception:
                    pass
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=res.stdout or "",
                error=f"claude timed out after {timeout_s}s",
                metadata=metadata,
            )

        # ---- Non-zero exit (with partial recovery) ----
        if res.returncode != 0:
            err = (res.stderr or "claude failed").strip()
            wall_elapsed = time.monotonic() - wall_start

            # Check stderr AND raw_text for rate-limit indicators.  When the
            # CLI is rate-limited it often puts the error in stderr while
            # stream-json stdout still contains partial event JSON — so the
            # old ``is_error`` + ``raw_text`` check missed this case.
            if _looks_rate_limited(err) or _looks_rate_limited(raw_text):
                metadata["rate_limited"] = True
                metadata["wall_elapsed_s"] = round(wall_elapsed, 2)
                logger.warning(
                    "Claude backend rate-limited (non-zero exit) session=%s elapsed=%.1fs",
                    session_id,
                    wall_elapsed,
                )
                return AgentRunResult(
                    ok=False,
                    backend_name=self.name,
                    raw_output=raw_text,
                    error=f"rate limited (non-zero exit): {err[:300]}",
                    metadata=metadata,
                )

            # Guard against very fast failures being treated as valid partial
            # output.  A real agentic session that did useful work takes at
            # least MIN_PARTIAL_RECOVERY_SECONDS.  Anything shorter is almost
            # certainly a startup error, auth failure, or rate-limit that
            # didn't match the phrase list.
            if (raw_text or extracted) and wall_elapsed >= self.MIN_PARTIAL_RECOVERY_SECONDS:
                metadata["recovered_from_partial"] = "nonzero_exit"
                metadata["backend_error"] = err[:500]
                metadata["wall_elapsed_s"] = round(wall_elapsed, 2)
                logger.warning(
                    "Claude backend recovered partial output after non-zero exit session=%s elapsed=%.1fs",
                    session_id,
                    wall_elapsed,
                )
                return AgentRunResult(
                    ok=True,
                    backend_name=self.name,
                    raw_output=raw_text or (res.stdout or ""),
                    extracted_code=extracted,
                    metadata=metadata,
                )

            # Fast failure with no useful work — report as error.
            if wall_elapsed < self.MIN_PARTIAL_RECOVERY_SECONDS:
                metadata["wall_elapsed_s"] = round(wall_elapsed, 2)
                logger.warning(
                    "Claude backend failed too quickly to recover session=%s elapsed=%.1fs",
                    session_id,
                    wall_elapsed,
                )

            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=res.stdout or "",
                error=err,
                metadata=metadata,
            )

        # ---- Success with empty result text ----
        if not raw_text and not is_error:
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=res.stdout or "",
                error="claude returned no result text",
                metadata=metadata,
            )

        # ---- is_error flag set with no usable code ----
        if is_error and not extracted:
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=raw_text,
                error=f"claude is_error=true: {raw_text[:300]}",
                metadata=metadata,
            )

        return AgentRunResult(
            ok=True,
            backend_name=self.name,
            raw_output=raw_text,
            extracted_code=extracted,
            metadata=metadata,
        )
