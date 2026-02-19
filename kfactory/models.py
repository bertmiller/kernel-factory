from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class TaskType(str, Enum):
    OPTIMIZE = "optimize"
    MIGRATE = "migrate"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass
class TaskRecord:
    id: int
    run_id: str
    type: TaskType
    status: TaskStatus
    island_id: int | None
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    priority: int
    lease_until: float | None
    worker_id: str | None


@dataclass
class AgentRunResult:
    ok: bool
    backend_name: str
    raw_output: str = ""
    extracted_code: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class EvaluationResult:
    ok: bool
    cycles: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
