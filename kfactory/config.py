from __future__ import annotations

import ast
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class HarnessConfig:
    source_takehome_dir: str = "original_performance_takehome"
    target_filename: str = "perf_takehome.py"
    prompts_dir: str = "kfactory/prompts"

    num_populations: int = 4
    workers: int = 4
    optimize_queue_depth_per_island: int = 2
    individuals_per_generation: int = 1
    max_generations: int = 20
    generation_window_size: int = 2
    initial_single_task_generations: int = 2

    parent_weight_fitness: float = 0.75
    parent_weight_diversity: float = 0.25
    parent_softmax_temp: float = 0.2
    force_top_parent: int = 0

    cycle_seed: int = 123
    correctness_seeds: list[int] = field(default_factory=lambda: [123])

    baseline_cycles: float | None = None

    recent_optimize_titles_limit: int = 12
    optimize_context_small_recent_optimize_titles_limit: int = 6
    optimize_context_large_delta_cycles: float = 150.0

    migration_every_m_generations: int = 5
    migration_count: int = 2

    backend_weights: dict[str, float] = field(
        default_factory=lambda: {"claude": 1.0}
    )
    claude_model: str = "opus"
    claude_reasoning: str | None = None
    max_concurrent_claude: int | None = None
    codex_model: str = "gpt-5.3-codex-spark"
    codex_reasoning: str | None = None
    task_max_attempts: int = 3
    task_lease_seconds: int = 1800
    eval_timeout_seconds: int = 180
    agent_timeout_seconds: int = 2700
    codex_agent_timeout_seconds: int = 900
    worker_poll_seconds: float = 1.0
    scheduler_poll_seconds: float = 1.0

    max_prior_attempts: int = 4

    keep_failed_worktrees: bool = True
    cleanup_successful_worktrees: bool = True
    enable_local_fallback: bool = True
    stop_on_no_progress_seconds: int = 0

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "HarnessConfig":
        defaults = cls()
        payload = asdict(defaults)
        incoming = _extract_known_config_values(data or {}, set(payload))
        # Backward compatibility: legacy fields map to unified claude_model.
        if "claude_model" not in incoming:
            legacy = _extract_known_config_values(
                data or {}, {"optimize_model", "default_model"}
            )
            if "optimize_model" in legacy:
                incoming["claude_model"] = legacy["optimize_model"]
            elif "default_model" in legacy:
                incoming["claude_model"] = legacy["default_model"]
        payload.update(incoming)
        return cls(**payload)

    def to_mapping(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def load(cls, path: str | Path) -> "HarnessConfig":
        path = Path(path)
        text = path.read_text()
        data = _parse_mapping(text, path.suffix.lower())
        return cls.from_mapping(data)

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.write_text(json.dumps(self.to_mapping(), indent=2, sort_keys=True) + "\n")

    def resolved_source_dir(self, repo_root: Path) -> Path:
        p = Path(self.source_takehome_dir)
        if not p.is_absolute():
            p = repo_root / p
        return p.resolve()

    def resolved_prompts_dir(self, repo_root: Path) -> Path:
        p = Path(self.prompts_dir)
        if not p.is_absolute():
            p = repo_root / p
        return p.resolve()


def _parse_mapping(text: str, suffix: str) -> dict[str, Any]:
    stripped = text.strip()
    if not stripped:
        return {}

    # JSON first (deterministic and dependency-free)
    try:
        data = json.loads(stripped)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    # PyYAML if available.
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(stripped)
        if isinstance(data, dict):
            return data
    except Exception:
        pass

    # Minimal fallback parser for simple "key: value" mappings.
    out: dict[str, Any] = {}
    for raw_line in stripped.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if value == "":
            out[key] = None
            continue
        lowered = value.lower()
        if lowered in {"true", "false"}:
            out[key] = lowered == "true"
            continue
        try:
            out[key] = ast.literal_eval(value)
        except Exception:
            out[key] = value
    return out


def _extract_known_config_values(
    data: dict[str, Any], known_keys: set[str]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    # Traverse nested sections first, then let direct keys win at each level.
    for key, value in data.items():
        if isinstance(value, dict):
            out.update(_extract_known_config_values(value, known_keys))
    for key, value in data.items():
        if key in known_keys:
            out[key] = value
    return out


def _dump_yaml_like(data: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in data.items():
        lines.extend(_dump_kv(key, value))
    return "\n".join(lines) + "\n"


def _dump_kv(key: str, value: Any) -> list[str]:
    if isinstance(value, dict):
        lines = [f"{key}:"]
        for sub_k, sub_v in value.items():
            lines.append(f"  {sub_k}: {json.dumps(sub_v)}")
        return lines
    if isinstance(value, list):
        lines = [f"{key}:"]
        for item in value:
            lines.append(f"  - {json.dumps(item)}")
        return lines
    return [f"{key}: {json.dumps(value)}"]
