from __future__ import annotations

import random
from pathlib import Path

from ..models import AgentRunResult
from .common import extract_code_from_response


class LocalFallbackBackend:
    name = "local"

    def run(
        self,
        user_prompt: str,
        cwd: Path,
        timeout_s: int,
        system_prompt: str = "",
        **kwargs: object,
    ) -> AgentRunResult:
        parent = extract_code_from_response(user_prompt, "python")
        if not parent:
            # Prompt may not inline the code — try reading from the target file on disk
            target_path = cwd / "perf_takehome.py"
            if target_path.exists():
                try:
                    parent = target_path.read_text()
                except Exception:
                    parent = None
            if not parent:
                return AgentRunResult(
                    ok=False,
                    backend_name=self.name,
                    error="local fallback could not find parent code block",
                    raw_output="",
                )
        lines = parent.splitlines()
        tag = f"# local-mutation-{random.randint(100000, 999999)}"
        insert_at = 0
        for i, line in enumerate(lines):
            if line.strip().startswith("class "):
                insert_at = i
                break
        lines.insert(insert_at, tag)
        mutated = "\n".join(lines).rstrip() + "\n"
        return AgentRunResult(
            ok=True,
            backend_name=self.name,
            raw_output=(
                "<TITLE>Local fallback mutation marker</TITLE>\n"
                "<insights>Fallback backend inserted a traceability comment near the first class "
                "declaration.</insights>\n"
                f"<code>\n{mutated}\n</code>\n"
            ),
            extracted_code=mutated,
        )
