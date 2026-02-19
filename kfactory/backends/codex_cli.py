from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from ..models import AgentRunResult
from .common import extract_code_from_response, run_cli

logger = logging.getLogger(__name__)


class CodexCliBackend:
    name = "codex"

    def __init__(
        self,
        *,
        logs_dir: Path | None = None,
        sandbox: str = "workspace-write",
        full_auto: bool = True,
        model: str | None = None,
        reasoning: str | None = None,
    ):
        self.logs_dir = logs_dir or (Path.cwd() / "codex_logs")
        self.sandbox = sandbox
        self.full_auto = full_auto
        self.model = model
        self.reasoning = reasoning
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_dir = self.logs_dir / "codex_jsonl"
        self.jsonl_dir.mkdir(parents=True, exist_ok=True)

    def _build_prompt(self, user_prompt: str, system_prompt: str) -> str:
        if system_prompt.strip():
            return f"<<SYSTEM>>\n{system_prompt.strip()}\n<</SYSTEM>>\n\n{user_prompt}"
        return user_prompt

    def _content_to_text(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, str):
                    parts.append(block)
                    continue
                if not isinstance(block, dict):
                    continue
                text_value = block.get("text")
                if isinstance(text_value, str):
                    parts.append(text_value)
                    continue
                if block.get("type") in {"text", "input_text", "output_text"}:
                    maybe_text = block.get("text")
                    if isinstance(maybe_text, str):
                        parts.append(maybe_text)
            return "\n".join(p for p in parts if p)
        if isinstance(content, dict):
            text_value = content.get("text")
            if isinstance(text_value, str):
                return text_value
        return ""

    def _parse_json_events(self, stdout_text: str) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for raw_line in stdout_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
        return events

    def _extract_assistant_text(self, events: list[dict[str, Any]]) -> str:
        messages: list[str] = []
        for event in events:
            event_type = str(event.get("type", ""))

            if event_type in {"assistant", "assistant_message", "message"}:
                role = event.get("role")
                if role == "assistant":
                    text = self._content_to_text(event.get("content"))
                    if text:
                        messages.append(text)

            payload = event.get("payload")
            if isinstance(payload, dict):
                if payload.get("type") == "message" and payload.get("role") == "assistant":
                    text = self._content_to_text(payload.get("content"))
                    if text:
                        messages.append(text)
                if payload.get("type") == "message":
                    message = payload.get("message")
                    if isinstance(message, dict) and message.get("role") == "assistant":
                        text = self._content_to_text(message.get("content"))
                        if text:
                            messages.append(text)

            if event_type == "response_item":
                item = event.get("payload")
                if isinstance(item, dict) and item.get("type") == "message":
                    if item.get("role") == "assistant":
                        text = self._content_to_text(item.get("content"))
                        if text:
                            messages.append(text)

            response = event.get("response")
            if isinstance(response, dict):
                output_items = response.get("output")
                if isinstance(output_items, list):
                    for output_item in output_items:
                        if not isinstance(output_item, dict):
                            continue
                        if output_item.get("type") != "message" or output_item.get("role") != "assistant":
                            continue
                        text = self._content_to_text(output_item.get("content"))
                        if text:
                            messages.append(text)

        return messages[-1] if messages else ""

    @staticmethod
    def _model_flag_unsupported(output: str) -> bool:
        lowered = (output or "").lower()
        markers = [
            "unrecognized arguments: --model",
            "error: unrecognized arguments: --model",
            "unknown option: --model",
            "unknown argument '--model'",
            "error: unknown option '--model'",
        ]
        return any(marker in lowered for marker in markers)

    def run(
        self,
        user_prompt: str,
        cwd: Path,
        timeout_s: int,
        system_prompt: str = "",
        model: str | None = None,
        **kwargs: object,
    ) -> AgentRunResult:
        session_id = f"codex-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        last_message_path = self.logs_dir / f"session_{session_id}_last.txt"
        stdout_path = self.jsonl_dir / f"{session_id}.stdout.jsonl"
        stderr_path = self.jsonl_dir / f"{session_id}.stderr.log"
        try:
            stdout_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            stdout_path.write_text("")
            stderr_path.write_text("")
        except Exception as exc:
            logger.warning("Failed initializing Codex backend logs: %s", exc)
        effective_model = (model or self.model or "").strip()
        cmd = [
            "codex",
            "exec",
            "--json",
            "--output-last-message",
            str(last_message_path),
            "--sandbox",
            self.sandbox,
            "--skip-git-repo-check",
        ]
        if effective_model:
            cmd.extend(["--model", effective_model])
        if self.reasoning:
            cmd.extend(["-c", f'model_reasoning_effort="{self.reasoning}"'])
        if self.full_auto:
            cmd.append("--full-auto")
        # Read prompt from stdin to avoid very long argv payloads.
        cmd.append("-")

        prompt = self._build_prompt(user_prompt, system_prompt)
        model_fallback = False

        res = run_cli(
            cmd,
            cwd=cwd,
            timeout_seconds=timeout_s,
            input_text=prompt,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            # Guard against codex CLI sessions that emit completion events but
            # never exit the process cleanly.
            # Keep both strict and loose markers to tolerate JSON spacing/format drift.
            early_exit_markers=['"type":"turn.completed"', "turn.completed"],
            early_exit_grace_seconds=8.0,
        )
        if effective_model and res.returncode != 0 and self._model_flag_unsupported(
            " ".join([res.stdout or "", res.stderr or ""])
        ):
            # Backward compatibility: old codex versions do not yet expose
            # a `--model` flag. Retry without it.
            cmd = [
                "codex",
                "exec",
                "--json",
                "--output-last-message",
                str(last_message_path),
                "--sandbox",
                self.sandbox,
                "--skip-git-repo-check",
            ]
            if self.reasoning:
                cmd.extend(["-c", f'model_reasoning_effort="{self.reasoning}"'])
            if self.full_auto:
                cmd.append("--full-auto")
            cmd.append("-")
            res = run_cli(
                cmd,
                cwd=cwd,
                timeout_seconds=timeout_s,
                input_text=prompt,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                early_exit_markers=['"type":"turn.completed"', "turn.completed"],
                early_exit_grace_seconds=8.0,
            )
            model_fallback = True
        metadata = {
            "session_id": session_id,
            "stdout_log": str(stdout_path),
            "stderr_log": str(stderr_path),
            "last_message_path": str(last_message_path),
            "requested_model": effective_model or None,
        }
        if model_fallback:
            metadata["model_fallback"] = "unsupported"

        events = self._parse_json_events(res.stdout or "")
        assistant_text = self._extract_assistant_text(events)
        last_message_raw = ""
        if last_message_path.exists():
            try:
                last_message_raw = last_message_path.read_text()
            except Exception as exc:
                logger.warning("Failed reading Codex last message file: %s", exc)
        recovered_raw = (last_message_raw or assistant_text or "").strip()
        recovered_code = extract_code_from_response(recovered_raw, "python") if recovered_raw else None

        if res.timed_out:
            if recovered_raw:
                metadata["recovered_from_partial"] = "timeout"
                logger.warning(
                    "Codex backend recovered partial output after timeout session=%s",
                    session_id,
                )
                return AgentRunResult(
                    ok=True,
                    backend_name=self.name,
                    raw_output=recovered_raw,
                    extracted_code=recovered_code,
                    metadata=metadata,
                )
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=res.stdout or "",
                error=f"codex timed out after {timeout_s}s",
                metadata=metadata,
            )
        if res.returncode != 0:
            err = (res.stderr or "codex failed").strip()
            if recovered_raw:
                metadata["recovered_from_partial"] = "nonzero_exit"
                metadata["backend_error"] = err[:500]
                logger.warning(
                    "Codex backend recovered partial output after non-zero exit session=%s",
                    session_id,
                )
                return AgentRunResult(
                    ok=True,
                    backend_name=self.name,
                    raw_output=recovered_raw,
                    extracted_code=recovered_code,
                    metadata=metadata,
                )
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=res.stdout or "",
                error=err,
                metadata=metadata,
            )

        raw = last_message_raw
        if not raw:
            raw = assistant_text
        if not raw:
            return AgentRunResult(
                ok=False,
                backend_name=self.name,
                raw_output=res.stdout or "",
                error="codex returned no assistant message",
                metadata=metadata,
            )

        return AgentRunResult(
            ok=True,
            backend_name=self.name,
            raw_output=raw,
            extracted_code=extract_code_from_response(raw, "python"),
            metadata=metadata,
        )
