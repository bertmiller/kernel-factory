from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import EvaluationResult


@dataclass
class EvaluatorSettings:
    cycle_seed: int
    correctness_seeds: list[int]
    timeout_seconds: int


class Evaluator:
    def __init__(self, settings: EvaluatorSettings):
        self.settings = settings

    def evaluate(self, worktree_path: Path, timeout_seconds: int | None = None) -> EvaluationResult:
        cmd = [
            "python",
            "evaluate.py",
            "--json",
            "--cycle-seed",
            str(self.settings.cycle_seed),
            "--correctness-seeds",
            ",".join(str(s) for s in self.settings.correctness_seeds),
        ]
        timeout = timeout_seconds if timeout_seconds is not None else self.settings.timeout_seconds
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(worktree_path),
                text=True,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return EvaluationResult(ok=False, error="evaluation timed out")
        except Exception as exc:  # pragma: no cover
            return EvaluationResult(ok=False, error=str(exc))

        stdout = (proc.stdout or "").strip()
        if not stdout:
            return EvaluationResult(
                ok=False,
                error=f"evaluation produced no output (stderr={proc.stderr.strip()[:300]})",
            )

        try:
            data = self._parse_json(stdout)
        except Exception as exc:
            return EvaluationResult(
                ok=False,
                error=f"failed to parse evaluation JSON: {exc}",
                raw={"stdout": stdout, "stderr": proc.stderr},
            )

        ok = bool(data.get("correct", False))
        cycles = data.get("cycles", {}).get("value")
        try:
            cycles_value = float(cycles) if cycles is not None else None
        except Exception:
            cycles_value = None
        if proc.returncode != 0 and ok:
            # Keep correctness truth from JSON even if script exits non-zero unexpectedly.
            pass
        return EvaluationResult(
            ok=ok,
            cycles=cycles_value,
            raw=data,
            error=None if ok else "; ".join(data.get("errors", [])[:3]) or "correctness failed",
        )

    def _parse_json(self, text: str) -> dict[str, Any]:
        # evaluate.py should emit only JSON, but tolerate extra lines by taking last JSON object.
        text = text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            lines = [ln for ln in text.splitlines() if ln.strip()]
            for ln in reversed(lines):
                ln = ln.strip()
                if ln.startswith("{") and ln.endswith("}"):
                    return json.loads(ln)
            raise
