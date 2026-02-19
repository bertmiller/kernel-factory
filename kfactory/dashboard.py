from __future__ import annotations

import json
import logging
import mimetypes
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

_STREAM_TO_METADATA_KEY = {
    "stdout": "stdout_log",
    "stderr": "stderr_log",
    "last": "last_message_path",
    "debug": "debug_log",
}

_CODEX_STDOUT_RE = re.compile(r"^(codex-\d+-[0-9a-fA-F]+)\.stdout\.jsonl$")
_CODEX_STDERR_RE = re.compile(r"^(codex-\d+-[0-9a-fA-F]+)\.stderr\.log$")
_CODEX_LAST_RE = re.compile(r"^session_(codex-\d+-[0-9a-fA-F]+)_last\.txt$")

# Claude session log patterns (files live directly under logs_dir/).
_CLAUDE_STDOUT_RE = re.compile(r"^session_(claude-\d+-[0-9a-fA-F]+)\.stdout\.json$")
_CLAUDE_STDERR_RE = re.compile(r"^session_(claude-\d+-[0-9a-fA-F]+)\.stderr\.log$")
_CLAUDE_DEBUG_RE = re.compile(r"^session_(claude-\d+-[0-9a-fA-F]+)\.log$")
_PROMPT_STAGES = (
    "optimize",
)


def _backend_session_prefix(backend: str | None) -> str | None:
    backend_name = (backend or "").strip().lower()
    if not backend_name:
        return None
    if "codex" in backend_name:
        return "codex-"
    if "claude" in backend_name:
        return "claude-"
    return None


def _json_loads_safe(value: Any, fallback: Any) -> Any:
    if not isinstance(value, str) or not value.strip():
        return fallback
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _downsample_points(points: list[dict[str, Any]], max_points: int) -> list[dict[str, Any]]:
    if max_points <= 0 or len(points) <= max_points:
        return points
    step = len(points) / float(max_points)
    sampled: list[dict[str, Any]] = []
    cursor = 0.0
    while int(cursor) < len(points) and len(sampled) < max_points:
        sampled.append(points[int(cursor)])
        cursor += step
    if sampled and sampled[-1] is not points[-1]:
        sampled[-1] = points[-1]
    return sampled


@dataclass(frozen=True)
class _RunLocation:
    run_id: str
    run_dir: Path
    db_path: Path


@dataclass(frozen=True)
class _BackendLogCandidate:
    session_id: str
    timestamp: float | None
    metadata: dict[str, str]


class DashboardStore:
    def __init__(self, runs_root: Path):
        self.runs_root = runs_root.resolve()

    def list_runs(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for run_dir in self._run_directories():
            run_id = run_dir.name
            db_path = run_dir / "evolution.sqlite"
            item: dict[str, Any] = {
                "run_id": run_id,
                "run_dir": str(run_dir),
                "db_exists": db_path.exists(),
                "updated_at": _coerce_float(run_dir.stat().st_mtime),
            }
            if db_path.exists():
                try:
                    with self._connect_by_path(db_path) as conn:
                        run_row = conn.execute(
                            """
                            SELECT run_id, status, best_cycles, best_individual_id, created_at, updated_at
                            FROM runs
                            ORDER BY created_at DESC
                            LIMIT 1
                            """
                        ).fetchone()
                        accepted = conn.execute(
                            """
                            SELECT COUNT(*) AS c
                            FROM individuals
                            WHERE run_id = ? AND status = 'accepted'
                            """,
                            (run_id,),
                        ).fetchone()
                    if run_row is not None:
                        item.update(
                            {
                                "run_id": str(run_row["run_id"]),
                                "status": str(run_row["status"]),
                                "best_cycles": _coerce_float(run_row["best_cycles"]),
                                "best_individual_id": _coerce_int(run_row["best_individual_id"]),
                                "created_at": _coerce_float(run_row["created_at"]),
                                "updated_at": _coerce_float(run_row["updated_at"])
                                or item["updated_at"],
                                "accepted_count": int(accepted["c"]) if accepted else 0,
                            }
                        )
                except sqlite3.Error as exc:
                    item["error"] = f"{type(exc).__name__}: {exc}"
            rows.append(item)
        rows.sort(key=lambda r: float(r.get("updated_at") or 0.0), reverse=True)
        return rows

    def resolve_run_id(self, requested_run_id: str | None, *, latest: bool) -> str:
        if requested_run_id:
            location = self._run_location(requested_run_id)
            if not location.db_path.exists():
                raise KeyError(f"Run exists but DB is missing: {requested_run_id}")
            return requested_run_id
        runs = self.list_runs()
        if not runs:
            raise KeyError("No runs found under runs root.")
        if latest:
            return str(runs[0]["run_id"])
        return str(runs[0]["run_id"])

    def run_overview(self, run_id: str) -> dict[str, Any]:
        with self._connect(run_id) as conn:
            run = conn.execute(
                """
                SELECT run_id, status, best_individual_id, best_cycles, created_at, updated_at,
                       window_index, window_size, cycle_seed
                FROM runs
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if run is None:
                raise KeyError(f"Run not found in DB: {run_id}")

            status_rows = conn.execute(
                """
                SELECT status, COUNT(*) AS c
                FROM individuals
                WHERE run_id = ?
                GROUP BY status
                """,
                (run_id,),
            ).fetchall()
            status_counts = {str(r["status"]): int(r["c"]) for r in status_rows}
            indiv_total = int(sum(status_counts.values()))

            eval_row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM evaluations
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            eval_count = int(eval_row["c"]) if eval_row else 0

            correctness_row = conn.execute(
                """
                SELECT SUM(correctness_ok) AS ok
                FROM individuals
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            correctness_ok = int(correctness_row["ok"] or 0) if correctness_row else 0

            task_rows = conn.execute(
                """
                SELECT status, COUNT(*) AS c
                FROM tasks
                WHERE run_id = ?
                GROUP BY status
                """,
                (run_id,),
            ).fetchall()
            task_counts = {str(r["status"]): int(r["c"]) for r in task_rows}

            pop_rows = conn.execute(
                """
                SELECT
                    p.island_id,
                    p.generation,
                    p.accepted_in_generation,
                    p.best_individual_id,
                    p.best_cycles,
                    COALESCE(ind.accepted_total, 0) AS accepted_total,
                    COALESCE(ind.rejected_total, 0) AS rejected_total,
                    COALESCE(ind.best_observed_cycles, p.best_cycles) AS observed_best_cycles
                FROM populations p
                LEFT JOIN (
                    SELECT
                        island_id,
                        SUM(CASE WHEN status = 'accepted' THEN 1 ELSE 0 END) AS accepted_total,
                        SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected_total,
                        MIN(CASE WHEN status = 'accepted' THEN cycles END) AS best_observed_cycles
                    FROM individuals
                    WHERE run_id = ?
                    GROUP BY island_id
                ) ind
                    ON ind.island_id = p.island_id
                WHERE p.run_id = ?
                ORDER BY p.island_id ASC
                """,
                (run_id, run_id),
            ).fetchall()
            populations: list[dict[str, Any]] = []
            for row in pop_rows:
                populations.append(
                    {
                        "island_id": int(row["island_id"]),
                        "generation": int(row["generation"]),
                        "accepted_in_generation": int(row["accepted_in_generation"]),
                        "best_individual_id": _coerce_int(row["best_individual_id"]),
                        "best_cycles": _coerce_float(row["best_cycles"]),
                        "accepted_total": int(row["accepted_total"]),
                        "rejected_total": int(row["rejected_total"]),
                        "observed_best_cycles": _coerce_float(row["observed_best_cycles"]),
                    }
                )

            workspace_sessions = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM workspace_sessions
                WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()

        return {
            "run": {
                "run_id": str(run["run_id"]),
                "status": str(run["status"]),
                "best_cycles": _coerce_float(run["best_cycles"]),
                "best_individual_id": _coerce_int(run["best_individual_id"]),
                "created_at": _coerce_float(run["created_at"]),
                "updated_at": _coerce_float(run["updated_at"]),
                "window_index": int(run["window_index"]),
                "window_size": int(run["window_size"]),
                "cycle_seed": int(run["cycle_seed"]),
            },
            "counts": {
                "individuals_total": indiv_total,
                "accepted": int(status_counts.get("accepted", 0)),
                "rejected": int(status_counts.get("rejected", 0)),
                "correctness_ok": correctness_ok,
                "evaluations": eval_count,
                "summaries": 0,
                "workspace_sessions": int(workspace_sessions["c"]) if workspace_sessions else 0,
                "tasks_pending": int(task_counts.get("pending", 0)),
                "tasks_running": int(task_counts.get("running", 0)),
                "tasks_succeeded": int(task_counts.get("succeeded", 0)),
                "tasks_failed": int(task_counts.get("failed", 0)),
            },
            "populations": populations,
        }

    def progression(self, run_id: str) -> dict[str, Any]:
        with self._connect(run_id) as conn:
            accepted_rows = conn.execute(
                """
                SELECT id, island_id, generation, cycles, created_at
                FROM individuals
                WHERE run_id = ? AND status = 'accepted' AND cycles IS NOT NULL
                ORDER BY id ASC
                """,
                (run_id,),
            ).fetchall()

            run_best_series: list[dict[str, Any]] = []
            island_best: dict[int, float] = {}
            island_series: dict[int, list[dict[str, Any]]] = {}
            current_best: float | None = None
            for idx, row in enumerate(accepted_rows, start=1):
                cycles = _coerce_float(row["cycles"])
                if cycles is None:
                    continue
                if current_best is None or cycles < current_best:
                    current_best = cycles
                island_id = int(row["island_id"])
                island_current = island_best.get(island_id)
                if island_current is None or cycles < island_current:
                    island_current = cycles
                    island_best[island_id] = cycles
                point = {
                    "accepted_index": idx,
                    "individual_id": int(row["id"]),
                    "island_id": island_id,
                    "generation": int(row["generation"]),
                    "cycles": cycles,
                    "run_best_cycles": current_best,
                    "island_best_cycles": island_current,
                    "created_at": _coerce_float(row["created_at"]),
                }
                run_best_series.append(point)
                island_series.setdefault(island_id, []).append(point)

            generation_rows = conn.execute(
                """
                SELECT island_id, generation, COUNT(*) AS accepted_count, MIN(cycles) AS best_cycles, AVG(cycles) AS avg_cycles
                FROM individuals
                WHERE run_id = ? AND status = 'accepted' AND cycles IS NOT NULL
                GROUP BY island_id, generation
                ORDER BY generation ASC, island_id ASC
                """,
                (run_id,),
            ).fetchall()
            generation_points = [
                {
                    "island_id": int(r["island_id"]),
                    "generation": int(r["generation"]),
                    "accepted_count": int(r["accepted_count"]),
                    "best_cycles": _coerce_float(r["best_cycles"]),
                    "avg_cycles": _coerce_float(r["avg_cycles"]),
                }
                for r in generation_rows
            ]

        island_best_series = [
            {
                "island_id": island_id,
                "points": _downsample_points(points, max_points=500),
            }
            for island_id, points in sorted(island_series.items(), key=lambda item: item[0])
        ]
        return {
            "run_best_series": _downsample_points(run_best_series, max_points=1400),
            "island_best_series": island_best_series,
            "generation_points": generation_points,
            "accepted_samples": len(run_best_series),
        }

    def list_individuals(
        self,
        run_id: str,
        *,
        limit: int = 80,
        offset: int = 0,
        status: str | None = None,
        island_id: int | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 300))
        safe_offset = max(0, int(offset))
        where = ["run_id = ?"]
        params: list[Any] = [run_id]

        if status and status != "all":
            where.append("status = ?")
            params.append(status)
        if island_id is not None:
            where.append("island_id = ?")
            params.append(int(island_id))
        if query:
            q = query.strip()
            if q:
                where.append(
                    "(CAST(id AS TEXT) = ? OR CAST(parent_id AS TEXT) = ? OR lower(COALESCE(backend, '')) LIKE ? OR lower(status) LIKE ?)"
                )
                q_like = f"%{q.lower()}%"
                params.extend([q, q, q_like, q_like])

        where_sql = " AND ".join(where)
        with self._connect(run_id) as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM individuals WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT id, island_id, generation, status, parent_id, secondary_parent_id, backend,
                       cycles, correctness_ok, metadata_json, created_at
                FROM individuals
                WHERE {where_sql}
                ORDER BY id DESC
                LIMIT ? OFFSET ?
                """,
                tuple([*params, safe_limit, safe_offset]),
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            metadata = _json_loads_safe(row["metadata_json"], {})
            if not isinstance(metadata, dict):
                metadata = {}
            items.append(
                {
                    "id": int(row["id"]),
                    "island_id": int(row["island_id"]),
                    "generation": int(row["generation"]),
                    "status": str(row["status"]),
                    "parent_id": _coerce_int(row["parent_id"]),
                    "secondary_parent_id": _coerce_int(row["secondary_parent_id"]),
                    "backend": str(row["backend"]) if row["backend"] is not None else None,
                    "cycles": _coerce_float(row["cycles"]),
                    "correctness_ok": bool(int(row["correctness_ok"])),
                    "created_at": _coerce_float(row["created_at"]),
                    "metadata": {
                        "task_id": _coerce_int(metadata.get("task_id")),
                        "reason": str(metadata.get("reason", ""))[:200] if "reason" in metadata else "",
                        "fallback_from": metadata.get("fallback_from"),
                        "fallback_reason": str(metadata.get("fallback_reason", ""))[:180]
                        if "fallback_reason" in metadata
                        else "",
                    },
                }
            )

        total = int(total_row["c"]) if total_row else 0
        return {
            "items": items,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def individual_detail(self, run_id: str, individual_id: int) -> dict[str, Any]:
        with self._connect(run_id) as conn:
            row = conn.execute(
                """
                SELECT *
                FROM individuals
                WHERE run_id = ? AND id = ?
                LIMIT 1
                """,
                (run_id, individual_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Individual not found: {individual_id}")

            metadata = _json_loads_safe(row["metadata_json"], {})
            if not isinstance(metadata, dict):
                metadata = {}

            evaluation_row = conn.execute(
                """
                SELECT id, correct, cycles, raw_json, created_at
                FROM evaluations
                WHERE run_id = ? AND individual_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (run_id, individual_id),
            ).fetchone()

            summary_row = None

            parent = self._minimal_individual(
                conn,
                run_id=run_id,
                individual_id=_coerce_int(row["parent_id"]),
            )
            secondary_parent = self._minimal_individual(
                conn,
                run_id=run_id,
                individual_id=_coerce_int(row["secondary_parent_id"]),
            )
            children = [
                {
                    "id": int(child["id"]),
                    "island_id": int(child["island_id"]),
                    "generation": int(child["generation"]),
                    "status": str(child["status"]),
                    "cycles": _coerce_float(child["cycles"]),
                    "backend": str(child["backend"]) if child["backend"] is not None else None,
                }
                for child in conn.execute(
                    """
                    SELECT id, island_id, generation, status, cycles, backend
                    FROM individuals
                    WHERE run_id = ? AND (parent_id = ? OR secondary_parent_id = ?)
                    ORDER BY id DESC
                    LIMIT 50
                    """,
                    (run_id, individual_id, individual_id),
                ).fetchall()
            ]

            task_id = _coerce_int(metadata.get("task_id"))
            task_row = None
            session_row = None
            if task_id is not None:
                task_row = conn.execute(
                    """
                    SELECT id, type, status, island_id, payload_json, error, attempts, max_attempts, created_at, updated_at
                    FROM tasks
                    WHERE run_id = ? AND id = ?
                    LIMIT 1
                    """,
                    (run_id, task_id),
                ).fetchone()
                session_row = conn.execute(
                    """
                    SELECT id, task_id, backend, status, kept_for_debug, worktree_path, branch_name, created_at, finished_at
                    FROM workspace_sessions
                    WHERE run_id = ? AND task_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (run_id, task_id),
                ).fetchone()

        source_text = str(row["source_code"] or "")
        log_entries = self._resolve_log_entries(run_id, metadata)
        log_streams = [name for name, entry in log_entries.items() if entry["exists"]]
        evaluation_data = (
            {
                "id": int(evaluation_row["id"]),
                "correct": bool(int(evaluation_row["correct"])),
                "cycles": _coerce_float(evaluation_row["cycles"]),
                "raw": _json_loads_safe(evaluation_row["raw_json"], {}),
                "created_at": _coerce_float(evaluation_row["created_at"]),
            }
            if evaluation_row is not None
            else None
        )

        task_data = None
        if task_row is not None:
            task_data = {
                "id": int(task_row["id"]),
                "type": str(task_row["type"]),
                "status": str(task_row["status"]),
                "island_id": _coerce_int(task_row["island_id"]),
                "payload": _json_loads_safe(task_row["payload_json"], {}),
                "error": str(task_row["error"]) if task_row["error"] is not None else "",
                "attempts": int(task_row["attempts"]),
                "max_attempts": int(task_row["max_attempts"]),
                "created_at": _coerce_float(task_row["created_at"]),
                "updated_at": _coerce_float(task_row["updated_at"]),
            }

        workspace_session = None
        if session_row is not None:
            started = _coerce_float(session_row["created_at"])
            finished = _coerce_float(session_row["finished_at"])
            workspace_session = {
                "id": int(session_row["id"]),
                "task_id": int(session_row["task_id"]),
                "backend": str(session_row["backend"]) if session_row["backend"] is not None else None,
                "status": str(session_row["status"]),
                "kept_for_debug": bool(int(session_row["kept_for_debug"])),
                "worktree_path": str(session_row["worktree_path"]),
                "branch_name": str(session_row["branch_name"]),
                "created_at": started,
                "finished_at": finished,
                "duration_seconds": (
                    max(0.0, finished - started)
                    if started is not None and finished is not None
                    else None
                ),
            }

        return {
            "individual": {
                "id": int(row["id"]),
                "run_id": str(row["run_id"]),
                "island_id": int(row["island_id"]),
                "generation": int(row["generation"]),
                "status": str(row["status"]),
                "parent_id": _coerce_int(row["parent_id"]),
                "secondary_parent_id": _coerce_int(row["secondary_parent_id"]),
                "backend": str(row["backend"]) if row["backend"] is not None else None,
                "cycles": _coerce_float(row["cycles"]),
                "correctness_ok": bool(int(row["correctness_ok"])),
                "created_at": _coerce_float(row["created_at"]),
                "metadata": metadata,
                "source_code": source_text,
                "source_line_count": len(source_text.splitlines()),
            },
            "evaluation": evaluation_data,
            "summary": (
                {
                    "summary": _json_loads_safe(summary_row["summary_json"], {}),
                    "created_at": _coerce_float(summary_row["created_at"]),
                }
                if summary_row is not None
                else None
            ),
            "lineage": {
                "parent": parent,
                "secondary_parent": secondary_parent,
                "children": children,
            },
            "task": task_data,
            "workspace_session": workspace_session,
            "backend_logs": {
                "streams": log_entries,
                "available_streams": log_streams,
            },
        }

    def list_sessions(self, run_id: str, *, limit: int = 120) -> dict[str, Any]:
        safe_limit = max(1, min(limit, 500))
        query_limit = max(safe_limit, min(2500, safe_limit * 8))
        with self._connect(run_id) as conn:
            rows = conn.execute(
                """
                SELECT
                    ws.id,
                    ws.task_id,
                    ws.worktree_path,
                    ws.branch_name,
                    ws.backend AS workspace_backend,
                    ws.status AS workspace_status,
                    ws.kept_for_debug,
                    ws.created_at AS workspace_created_at,
                    ws.finished_at,
                    t.type AS task_type,
                    t.status AS task_status,
                    t.island_id AS task_island_id,
                    t.payload_json AS task_payload_json,
                    t.error AS task_error
                FROM workspace_sessions ws
                LEFT JOIN tasks t ON t.id = ws.task_id
                WHERE ws.run_id = ?
                ORDER BY ws.id DESC
                LIMIT ?
                """,
                (run_id, query_limit),
            ).fetchall()

            # Resume/retry flows can leave older workspace sessions as "running"
            # for the same task; keep only the newest running session per task.
            filtered_rows: list[sqlite3.Row] = []
            seen_running_tasks: set[int] = set()
            for row in rows:
                task_id = _coerce_int(row["task_id"])
                ws_status = str(row["workspace_status"] or "")
                if ws_status == "running" and task_id is not None:
                    if task_id in seen_running_tasks:
                        continue
                    seen_running_tasks.add(task_id)
                filtered_rows.append(row)
                if len(filtered_rows) >= safe_limit:
                    break

            rows = filtered_rows
            task_ids = {
                int(r["task_id"])
                for r in rows
                if r["task_id"] is not None and _coerce_int(r["task_id"]) is not None
            }
            individual_by_task = self._task_individual_map(conn, run_id, task_ids)
            parent_ids: set[int] = set()
            task_payload_by_session_id: dict[int, dict[str, Any]] = {}
            for row in rows:
                session_id = _coerce_int(row["id"])
                if session_id is None:
                    continue
                payload = _json_loads_safe(row["task_payload_json"], {})
                if not isinstance(payload, dict):
                    payload = {}
                task_payload_by_session_id[session_id] = payload
                maybe_parent = _coerce_int(payload.get("parent_id"))
                if maybe_parent is not None and maybe_parent > 0:
                    parent_ids.add(maybe_parent)

            parent_by_id: dict[int, dict[str, Any]] = {}
            if parent_ids:
                placeholders = ",".join("?" for _ in parent_ids)
                parent_rows = conn.execute(
                    f"""
                    SELECT id, island_id, generation, status, cycles, backend, metadata_json
                    FROM individuals
                    WHERE run_id = ? AND id IN ({placeholders})
                    """,
                    (run_id, *sorted(parent_ids)),
                ).fetchall()
                for row in parent_rows:
                    parent_id = _coerce_int(row["id"])
                    if parent_id is None:
                        continue
                    metadata = _json_loads_safe(row["metadata_json"], {})
                    if not isinstance(metadata, dict):
                        metadata = {}
                    parent_by_id[parent_id] = {
                        "id": parent_id,
                        "island_id": _coerce_int(row["island_id"]),
                        "generation": _coerce_int(row["generation"]),
                        "status": str(row["status"]),
                        "cycles": _coerce_float(row["cycles"]),
                        "backend": str(row["backend"]) if row["backend"] is not None else None,
                        "optimize_title": (
                            str(metadata.get("optimize_title"))
                            if isinstance(metadata.get("optimize_title"), str)
                            else None
                        ),
                    }

        backend_candidates = self._build_backend_log_candidates(run_id)
        used_inferred_ids: set[str] = set()
        now_ts = time.time()
        items: list[dict[str, Any]] = []
        for row in rows:
            task_id = _coerce_int(row["task_id"])
            session_id = _coerce_int(row["id"])
            individual_ref = individual_by_task.get(task_id) if task_id is not None else None
            started = _coerce_float(row["workspace_created_at"])
            finished = _coerce_float(row["finished_at"])
            inferred = False
            backend_session_id: str | None = None
            task_payload = task_payload_by_session_id.get(session_id or -1, {})
            parent_individual_id = _coerce_int(task_payload.get("parent_id"))
            parent_individual = (
                parent_by_id.get(parent_individual_id)
                if parent_individual_id is not None and parent_individual_id > 0
                else None
            )

            log_entries = (
                self._resolve_log_entries(run_id, individual_ref["metadata"])
                if individual_ref is not None
                else {k: {"path": "", "exists": False, "size_bytes": None} for k in _STREAM_TO_METADATA_KEY}
            )
            available = [name for name, entry in log_entries.items() if entry["exists"]]
            if individual_ref is not None:
                maybe_sid = individual_ref["metadata"].get("session_id")
                if maybe_sid is not None:
                    backend_session_id = str(maybe_sid)

            if not available:
                workspace_backend = (
                    str(row["workspace_backend"])
                    if row["workspace_backend"] is not None
                    else None
                )
                inferred_metadata, inferred_sid = self._infer_backend_metadata_for_workspace_session(
                    run_id,
                    started_at=started,
                    finished_at=finished,
                    backend_name=workspace_backend,
                    candidates=backend_candidates,
                    used_session_ids=used_inferred_ids,
                )
                if inferred_metadata is not None:
                    inferred_entries = self._resolve_log_entries(run_id, inferred_metadata)
                    inferred_available = [
                        name for name, entry in inferred_entries.items() if entry["exists"]
                    ]
                    if inferred_available:
                        log_entries = inferred_entries
                        available = inferred_available
                        inferred = True
                        if inferred_sid:
                            backend_session_id = inferred_sid
                            used_inferred_ids.add(inferred_sid)

            items.append(
                {
                    "id": int(row["id"]),
                    "task_id": task_id,
                    "task_type": str(row["task_type"]) if row["task_type"] is not None else None,
                    "task_status": str(row["task_status"]) if row["task_status"] is not None else None,
                    "task_island_id": _coerce_int(row["task_island_id"]),
                    "task_payload": task_payload,
                    "task_error": str(row["task_error"]) if row["task_error"] is not None else "",
                    "workspace_backend": str(row["workspace_backend"])
                    if row["workspace_backend"] is not None
                    else None,
                    "workspace_status": str(row["workspace_status"]),
                    "kept_for_debug": bool(int(row["kept_for_debug"])),
                    "worktree_path": str(row["worktree_path"]),
                    "branch_name": str(row["branch_name"]),
                    "created_at": started,
                    "finished_at": finished,
                    "duration_seconds": (
                        max(0.0, finished - started)
                        if started is not None and finished is not None
                        else (
                            max(0.0, now_ts - started)
                            if started is not None
                            else None
                        )
                    ),
                    "individual": (
                        {
                            "id": individual_ref["individual_id"],
                            "status": individual_ref["status"],
                            "backend": individual_ref["backend"],
                            "cycles": individual_ref["cycles"],
                        }
                        if individual_ref is not None
                        else None
                    ),
                    "parent_individual": parent_individual,
                    "backend_logs": (
                        {
                            "session_id": backend_session_id,
                            "log_streams": log_entries,
                            "available_streams": available,
                            "inferred": inferred,
                        }
                        if individual_ref is not None or inferred
                        else {
                            "session_id": None,
                            "log_streams": log_entries,
                            "available_streams": available,
                            "inferred": False,
                        }
                    ),
                }
            )
        return {"items": items, "limit": safe_limit}

    def read_session_log(
        self,
        run_id: str,
        *,
        workspace_session_id: int,
        stream: str,
        max_bytes: int | None = 180_000,
    ) -> dict[str, Any]:
        stream_name = stream.strip().lower()
        if stream_name not in _STREAM_TO_METADATA_KEY:
            raise ValueError(f"Unsupported log stream: {stream}")

        with self._connect(run_id) as conn:
            session_row = conn.execute(
                """
                SELECT id, task_id, status, created_at, finished_at, backend
                FROM workspace_sessions
                WHERE run_id = ? AND id = ?
                LIMIT 1
                """,
                (run_id, workspace_session_id),
            ).fetchone()
            if session_row is None:
                raise KeyError(f"Workspace session not found: {workspace_session_id}")
            task_id = _coerce_int(session_row["task_id"])
            started_at = _coerce_float(session_row["created_at"])
            finished_at = _coerce_float(session_row["finished_at"])
            workspace_status = str(session_row["status"])
            workspace_backend = (
                str(session_row["backend"]) if session_row["backend"] is not None else None
            )

            if task_id is None:
                return {
                    "session_id": workspace_session_id,
                    "stream": stream_name,
                    "content": "",
                    "path": "",
                    "exists": False,
                    "truncated": False,
                    "error": "Session has no task id.",
                }
            by_task = self._task_individual_map(conn, run_id, {task_id})
            individual_ref = by_task.get(task_id)
            inferred = False
            backend_session_id: str | None = None

            log_entries = (
                self._resolve_log_entries(run_id, individual_ref["metadata"])
                if individual_ref is not None
                else {k: {"path": "", "exists": False, "size_bytes": None} for k in _STREAM_TO_METADATA_KEY}
            )
            if individual_ref is not None:
                maybe_sid = individual_ref["metadata"].get("session_id")
                if maybe_sid is not None:
                    backend_session_id = str(maybe_sid)

            selected = log_entries.get(stream_name)
            if selected is None or not selected.get("exists"):
                inferred_metadata = None
                inferred_sid = None
                candidates = self._build_backend_log_candidates(run_id)

                # Collect backend session IDs already claimed by individuals so
                # inference never double-assigns a log to a different session.
                claimed_session_ids = self._claimed_backend_session_ids(conn, run_id)

                if workspace_status == "running":
                    running_rows = conn.execute(
                        """
                        SELECT id, task_id, created_at, finished_at, backend
                        FROM workspace_sessions
                        WHERE run_id = ? AND status = 'running'
                        ORDER BY id DESC
                        LIMIT 2000
                        """,
                        (run_id,),
                    ).fetchall()

                    deduped_running_rows: list[sqlite3.Row] = []
                    seen_running_tasks: set[int] = set()
                    for running_row in running_rows:
                        running_task_id = _coerce_int(running_row["task_id"])
                        if running_task_id is not None:
                            if running_task_id in seen_running_tasks:
                                continue
                            seen_running_tasks.add(running_task_id)
                        deduped_running_rows.append(running_row)

                    used_session_ids: set[str] = set(claimed_session_ids)
                    for running_row in deduped_running_rows:
                        row_backend = (
                            str(running_row["backend"])
                            if running_row["backend"] is not None
                            else workspace_backend
                        )
                        row_metadata, row_sid = self._infer_backend_metadata_for_workspace_session(
                            run_id,
                            started_at=_coerce_float(running_row["created_at"]),
                            finished_at=_coerce_float(running_row["finished_at"]),
                            backend_name=row_backend,
                            candidates=candidates,
                            used_session_ids=used_session_ids,
                        )
                        if row_sid:
                            used_session_ids.add(row_sid)
                        if int(running_row["id"]) == int(workspace_session_id):
                            inferred_metadata = row_metadata
                            inferred_sid = row_sid
                            break
                else:
                    inferred_metadata, inferred_sid = self._infer_backend_metadata_for_workspace_session(
                        run_id,
                        started_at=started_at,
                        finished_at=finished_at,
                        backend_name=workspace_backend,
                        candidates=candidates,
                        used_session_ids=claimed_session_ids,
                    )
                if inferred_metadata is not None:
                    inferred_entries = self._resolve_log_entries(run_id, inferred_metadata)
                    selected = inferred_entries.get(stream_name)
                    if selected is not None and selected.get("exists"):
                        log_entries = inferred_entries
                        inferred = True
                        backend_session_id = inferred_sid

            selected = log_entries.get(stream_name)
            if selected is None or not selected.get("exists"):
                if workspace_status == "running":
                    error_message = (
                        "No log file is available yet for this running session. "
                        "Log files are written after the backend call returns."
                    )
                else:
                    error_message = "Log file not found for this session."
                return {
                    "session_id": workspace_session_id,
                    "stream": stream_name,
                    "content": "",
                    "path": str(selected.get("path") if selected else ""),
                    "exists": False,
                    "truncated": False,
                    "inferred": inferred,
                    "backend_session_id": backend_session_id,
                    "error": error_message,
                }
            path = Path(str(selected["path"]))
            read_limit: int | None
            if max_bytes is None or int(max_bytes) <= 0:
                read_limit = None
            else:
                read_limit = max(1_000, int(max_bytes))
            content, truncated = self._read_tail_text(path, max_bytes=read_limit)
            return {
                "session_id": workspace_session_id,
                "stream": stream_name,
                "content": content,
                "path": str(path),
                "exists": True,
                "size_bytes": selected.get("size_bytes"),
                "truncated": truncated,
                "inferred": inferred,
                "backend_session_id": backend_session_id,
            }

    def list_prompt_traces(
        self,
        run_id: str,
        *,
        stage: str | None = None,
        task_type: str | None = None,
        status: str | None = None,
        task_id: int | None = None,
        individual_id: int | None = None,
        limit: int = 40,
        offset: int = 0,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 300))
        safe_offset = max(0, int(offset))
        normalized_stage = (stage or "all").strip().lower() or "all"
        normalized_task_type = (task_type or "all").strip().lower() or "all"
        normalized_status = (status or "all").strip().lower() or "all"

        with self._connect(run_id) as conn:
            if not self._table_exists(conn, "prompt_traces"):
                stage_counts = {"all": 0}
                for name in _PROMPT_STAGES:
                    stage_counts[name] = 0
                return {
                    "items": [],
                    "total": 0,
                    "limit": safe_limit,
                    "offset": safe_offset,
                    "stage_counts": stage_counts,
                    "filters": {
                        "stage": normalized_stage,
                        "task_type": normalized_task_type,
                        "status": normalized_status,
                        "task_id": task_id,
                        "individual_id": individual_id,
                    },
                }

            where = ["run_id = ?"]
            params: list[Any] = [run_id]
            if normalized_stage != "all":
                where.append("stage = ?")
                params.append(normalized_stage)
            if normalized_task_type != "all":
                where.append("task_type = ?")
                params.append(normalized_task_type)
            if normalized_status == "ok":
                where.append("ok = 1")
            elif normalized_status == "error":
                where.append("ok = 0")
            if task_id is not None:
                where.append("task_id = ?")
                params.append(int(task_id))
            if individual_id is not None:
                where.append("individual_id = ?")
                params.append(int(individual_id))
            where_sql = " AND ".join(where)

            stage_where = ["run_id = ?"]
            stage_params: list[Any] = [run_id]
            if normalized_task_type != "all":
                stage_where.append("task_type = ?")
                stage_params.append(normalized_task_type)
            if normalized_status == "ok":
                stage_where.append("ok = 1")
            elif normalized_status == "error":
                stage_where.append("ok = 0")
            if task_id is not None:
                stage_where.append("task_id = ?")
                stage_params.append(int(task_id))
            if individual_id is not None:
                stage_where.append("individual_id = ?")
                stage_params.append(int(individual_id))
            stage_where_sql = " AND ".join(stage_where)

            total_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM prompt_traces WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT
                    id,
                    task_id,
                    task_type,
                    stage,
                    backend,
                    ok,
                    error,
                    system_prompt,
                    user_prompt,
                    response_text,
                    metadata_json,
                    individual_id,
                    workspace_session_id,
                    proposal_id,
                    created_at
                FROM prompt_traces
                WHERE {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                tuple([*params, safe_limit, safe_offset]),
            ).fetchall()
            stage_rows = conn.execute(
                f"""
                SELECT stage, COUNT(*) AS c
                FROM prompt_traces
                WHERE {stage_where_sql}
                GROUP BY stage
                """,
                tuple(stage_params),
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            items.append(
                {
                    "id": int(row["id"]),
                    "task_id": _coerce_int(row["task_id"]),
                    "task_type": str(row["task_type"]),
                    "stage": str(row["stage"]),
                    "backend": str(row["backend"]) if row["backend"] is not None else None,
                    "ok": bool(int(row["ok"])),
                    "error": str(row["error"] or ""),
                    "individual_id": _coerce_int(row["individual_id"]),
                    "workspace_session_id": _coerce_int(row["workspace_session_id"]),
                    "proposal_id": _coerce_int(row["proposal_id"]),
                    "created_at": _coerce_float(row["created_at"]),
                    "system_prompt_chars": len(str(row["system_prompt"] or "")),
                    "user_prompt_chars": len(str(row["user_prompt"] or "")),
                    "response_text_chars": len(str(row["response_text"] or "")),
                    "metadata": _json_loads_safe(row["metadata_json"], {}),
                }
            )

        stage_counts = {"all": 0}
        for name in _PROMPT_STAGES:
            stage_counts[name] = 0
        for row in stage_rows:
            stage_key = str(row["stage"] or "").strip()
            if not stage_key:
                continue
            stage_counts[stage_key] = int(row["c"])
            stage_counts["all"] += int(row["c"])

        total = int(total_row["c"] if total_row else 0)
        if normalized_stage == "all":
            stage_counts["all"] = total
        return {
            "items": items,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "stage_counts": stage_counts,
            "filters": {
                "stage": normalized_stage,
                "task_type": normalized_task_type,
                "status": normalized_status,
                "task_id": task_id,
                "individual_id": individual_id,
            },
        }

    def prompt_trace_detail(self, run_id: str, trace_id: int) -> dict[str, Any]:
        with self._connect(run_id) as conn:
            if not self._table_exists(conn, "prompt_traces"):
                raise KeyError("Prompt traces are not available for this run.")
            row = conn.execute(
                """
                SELECT
                    id,
                    run_id,
                    task_id,
                    task_type,
                    stage,
                    backend,
                    ok,
                    error,
                    system_prompt,
                    user_prompt,
                    response_text,
                    metadata_json,
                    individual_id,
                    workspace_session_id,
                    proposal_id,
                    created_at
                FROM prompt_traces
                WHERE run_id = ? AND id = ?
                LIMIT 1
                """,
                (run_id, trace_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Prompt trace not found: {trace_id}")
        system_prompt = str(row["system_prompt"] or "")
        user_prompt = str(row["user_prompt"] or "")
        response_text = str(row["response_text"] or "")
        return {
            "id": int(row["id"]),
            "run_id": str(row["run_id"]),
            "task_id": _coerce_int(row["task_id"]),
            "task_type": str(row["task_type"]),
            "stage": str(row["stage"]),
            "backend": str(row["backend"]) if row["backend"] is not None else None,
            "ok": bool(int(row["ok"])),
            "error": str(row["error"] or ""),
            "system_prompt": system_prompt,
            "user_prompt": user_prompt,
            "response_text": response_text,
            "metadata": _json_loads_safe(row["metadata_json"], {}),
            "individual_id": _coerce_int(row["individual_id"]),
            "workspace_session_id": _coerce_int(row["workspace_session_id"]),
            "proposal_id": _coerce_int(row["proposal_id"]),
            "created_at": _coerce_float(row["created_at"]),
            "system_prompt_chars": len(system_prompt),
            "user_prompt_chars": len(user_prompt),
            "response_text_chars": len(response_text),
        }

    def _run_directories(self) -> list[Path]:
        if not self.runs_root.exists():
            return []
        dirs = [p for p in self.runs_root.iterdir() if p.is_dir()]
        dirs.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        return dirs

    def _run_location(self, run_id: str) -> _RunLocation:
        run_dir = (self.runs_root / run_id).resolve()
        if not run_dir.exists() or not run_dir.is_dir():
            raise KeyError(f"Run directory not found: {run_id}")
        return _RunLocation(run_id=run_id, run_dir=run_dir, db_path=run_dir / "evolution.sqlite")

    @contextmanager
    def _connect(self, run_id: str) -> Iterator[sqlite3.Connection]:
        location = self._run_location(run_id)
        if not location.db_path.exists():
            raise KeyError(f"Run DB missing: {location.db_path}")
        with self._connect_by_path(location.db_path) as conn:
            yield conn

    @contextmanager
    def _connect_by_path(self, db_path: Path) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.Error:
            pass
        try:
            yield conn
        finally:
            conn.close()

    def _table_exists(self, conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def _minimal_individual(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str,
        individual_id: int | None,
    ) -> dict[str, Any] | None:
        if individual_id is None:
            return None
        row = conn.execute(
            """
            SELECT id, island_id, generation, status, cycles, backend
            FROM individuals
            WHERE run_id = ? AND id = ?
            LIMIT 1
            """,
            (run_id, individual_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "island_id": int(row["island_id"]),
            "generation": int(row["generation"]),
            "status": str(row["status"]),
            "cycles": _coerce_float(row["cycles"]),
            "backend": str(row["backend"]) if row["backend"] is not None else None,
        }

    def _parse_backend_session_timestamp(self, session_id: str) -> float | None:
        """Extract a Unix timestamp from a backend session ID.

        Both Codex (``codex-{ts_ms}-{hex}``) and Claude
        (``claude-{ts_ms}-{hex}``) session IDs embed a millisecond
        timestamp as the second component.
        """
        text = str(session_id or "").strip()
        if not (
            text.startswith("codex-")
            or text.startswith("claude-")
        ):
            return None
        parts = text.split("-", 2)
        if len(parts) < 3:
            return None
        try:
            raw_ts = int(parts[1])
        except (TypeError, ValueError):
            return None
        if raw_ts <= 0:
            return None
        # Session IDs are generated from time.time() * 1000 in this harness.
        if raw_ts >= 10_000_000_000:
            return float(raw_ts) / 1000.0
        return float(raw_ts)

    def _build_backend_log_candidates(self, run_id: str) -> list[_BackendLogCandidate]:
        run_dir = self._run_location(run_id).run_dir
        logs_dir = run_dir / "logs"
        jsonl_dir = logs_dir / "codex_jsonl"
        if not logs_dir.exists():
            return []

        by_session: dict[str, dict[str, str]] = {}
        ts_by_session: dict[str, float] = {}

        def _ensure_metadata(session_id: str) -> dict[str, str]:
            metadata = by_session.get(session_id)
            if metadata is None:
                metadata = {"session_id": session_id}
                by_session[session_id] = metadata
            return metadata

        # -- Codex JSONL logs (live under logs_dir/codex_jsonl/) --
        if jsonl_dir.exists() and jsonl_dir.is_dir():
            for path in jsonl_dir.iterdir():
                if not path.is_file():
                    continue
                name = path.name
                match_stdout = _CODEX_STDOUT_RE.match(name)
                if match_stdout:
                    sid = match_stdout.group(1)
                    _ensure_metadata(sid)["stdout_log"] = str(path)
                    ts_by_session.setdefault(sid, self._parse_backend_session_timestamp(sid) or path.stat().st_mtime)
                    continue
                match_stderr = _CODEX_STDERR_RE.match(name)
                if match_stderr:
                    sid = match_stderr.group(1)
                    _ensure_metadata(sid)["stderr_log"] = str(path)
                    ts_by_session.setdefault(sid, self._parse_backend_session_timestamp(sid) or path.stat().st_mtime)
                    continue

        # -- Codex "last message" files (live directly under logs_dir/) --
        for path in logs_dir.iterdir():
            if not path.is_file():
                continue
            match_last = _CODEX_LAST_RE.match(path.name)
            if match_last:
                sid = match_last.group(1)
                _ensure_metadata(sid)["last_message_path"] = str(path)
                ts_by_session.setdefault(sid, self._parse_backend_session_timestamp(sid) or path.stat().st_mtime)
                continue

            # -- Claude session logs (live directly under logs_dir/) --
            name = path.name
            match_claude_stdout = _CLAUDE_STDOUT_RE.match(name)
            if match_claude_stdout:
                sid = match_claude_stdout.group(1)
                _ensure_metadata(sid)["stdout_log"] = str(path)
                ts_by_session.setdefault(sid, self._parse_backend_session_timestamp(sid) or path.stat().st_mtime)
                continue
            match_claude_stderr = _CLAUDE_STDERR_RE.match(name)
            if match_claude_stderr:
                sid = match_claude_stderr.group(1)
                _ensure_metadata(sid)["stderr_log"] = str(path)
                ts_by_session.setdefault(sid, self._parse_backend_session_timestamp(sid) or path.stat().st_mtime)
                continue
            match_claude_debug = _CLAUDE_DEBUG_RE.match(name)
            if match_claude_debug:
                sid = match_claude_debug.group(1)
                _ensure_metadata(sid)["debug_log"] = str(path)
                ts_by_session.setdefault(sid, self._parse_backend_session_timestamp(sid) or path.stat().st_mtime)
                continue

        candidates: list[_BackendLogCandidate] = []
        for sid, metadata in by_session.items():
            if len(metadata) <= 1:
                continue
            candidates.append(
                _BackendLogCandidate(
                    session_id=sid,
                    timestamp=ts_by_session.get(sid),
                    metadata=metadata,
                )
            )

        candidates.sort(
            key=lambda item: (
                item.timestamp if item.timestamp is not None else float("-inf"),
                item.session_id,
            ),
            reverse=True,
        )
        return candidates

    def _infer_backend_metadata_for_workspace_session(
        self,
        run_id: str,
        *,
        started_at: float | None,
        finished_at: float | None,
        backend_name: str | None = None,
        candidates: list[_BackendLogCandidate] | None = None,
        used_session_ids: set[str] | None = None,
    ) -> tuple[dict[str, str] | None, str | None]:
        pool = candidates if candidates is not None else self._build_backend_log_candidates(run_id)
        if not pool:
            return None, None

        required_prefix = _backend_session_prefix(backend_name)
        used = used_session_ids if used_session_ids is not None else set()
        now_ts = time.time()
        best: _BackendLogCandidate | None = None
        best_score: tuple[float, float, float] | None = None

        for candidate in pool:
            if candidate.session_id in used:
                continue
            if required_prefix is not None and not candidate.session_id.startswith(required_prefix):
                continue

            ts = candidate.timestamp
            if ts is None:
                continue
            elif started_at is not None and finished_at is not None:
                lower = started_at - 600.0
                upper = finished_at + 600.0
                if lower <= ts <= upper:
                    # Match based on started_at since logs are created at session start
                    bucket = 0.0
                    distance = abs(ts - started_at)
                else:
                    continue
            elif started_at is not None:
                # Running sessions have no finished_at yet; prefer logs generated
                # shortly after session start.
                delta = ts - started_at
                if -600.0 <= delta <= 1_800.0:
                    bucket = 0.0
                    distance = abs(delta)
                else:
                    continue
            else:
                bucket = 0.0
                distance = abs(now_ts - ts)

            stream_count = float(sum(1 for key in _STREAM_TO_METADATA_KEY.values() if candidate.metadata.get(key)))
            score = (bucket, distance, -stream_count)
            if best is None or best_score is None or score < best_score:
                best = candidate
                best_score = score

        if best is None:
            return None, None
        return dict(best.metadata), best.session_id

    def _task_individual_map(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        task_ids: set[int],
    ) -> dict[int, dict[str, Any]]:
        if not task_ids:
            return {}
        rows = conn.execute(
            """
            SELECT id, backend, status, cycles, metadata_json
            FROM individuals
            WHERE run_id = ?
            ORDER BY id DESC
            """,
            (run_id,),
        ).fetchall()
        out: dict[int, dict[str, Any]] = {}
        pending = set(task_ids)
        for row in rows:
            metadata = _json_loads_safe(row["metadata_json"], {})
            if not isinstance(metadata, dict):
                continue
            task_id = _coerce_int(metadata.get("task_id"))
            if task_id is None or task_id not in pending:
                continue
            out[task_id] = {
                "individual_id": int(row["id"]),
                "backend": str(row["backend"]) if row["backend"] is not None else None,
                "status": str(row["status"]),
                "cycles": _coerce_float(row["cycles"]),
                "metadata": metadata,
            }
            pending.remove(task_id)
            if not pending:
                break
        return out

    def _claimed_backend_session_ids(
        self,
        conn: sqlite3.Connection,
        run_id: str,
    ) -> set[str]:
        """Return backend session IDs already stored in individual metadata."""
        rows = conn.execute(
            "SELECT metadata_json FROM individuals WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        out: set[str] = set()
        for row in rows:
            metadata = _json_loads_safe(row["metadata_json"], {})
            if isinstance(metadata, dict):
                sid = metadata.get("session_id")
                if sid is not None:
                    out.add(str(sid))
        return out

    def _resolve_log_entries(self, run_id: str, metadata: dict[str, Any]) -> dict[str, dict[str, Any]]:
        entries: dict[str, dict[str, Any]] = {}
        run_dir = self._run_location(run_id).run_dir
        for stream_name, metadata_key in _STREAM_TO_METADATA_KEY.items():
            raw_path = metadata.get(metadata_key)
            resolved = self._resolve_log_path(run_dir, raw_path)
            exists = bool(resolved and resolved.exists() and resolved.is_file())
            size_bytes = resolved.stat().st_size if exists else None
            entries[stream_name] = {
                "path": str(resolved) if resolved is not None else str(raw_path or ""),
                "exists": exists,
                "size_bytes": int(size_bytes) if size_bytes is not None else None,
            }
        return entries

    def _resolve_log_path(self, run_dir: Path, raw_path: Any) -> Path | None:
        if raw_path is None:
            return None
        text = str(raw_path).strip()
        if not text:
            return None
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = (run_dir / candidate).resolve()
        else:
            candidate = candidate.resolve()
        try:
            candidate.relative_to(run_dir)
        except ValueError:
            return None
        return candidate

    def _read_tail_text(self, path: Path, *, max_bytes: int | None) -> tuple[str, bool]:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            if max_bytes is None:
                fh.seek(0)
                raw = fh.read()
                return raw.decode("utf-8", errors="replace"), False
            if size <= max_bytes:
                fh.seek(0)
                raw = fh.read()
                return raw.decode("utf-8", errors="replace"), False
            fh.seek(max(0, size - max_bytes))
            raw = fh.read()
            return raw.decode("utf-8", errors="replace"), True


class DashboardApp:
    def __init__(
        self,
        *,
        runs_root: Path,
        default_run_id: str | None,
        prefer_latest: bool,
    ):
        self.store = DashboardStore(runs_root)
        self.default_run_id = default_run_id
        self.prefer_latest = bool(prefer_latest)
        self.static_dir = Path(__file__).resolve().parent / "dashboard_static"

    def resolve_run_id(self, requested: str | None) -> str:
        if requested:
            return self.store.resolve_run_id(requested, latest=False)
        if self.default_run_id:
            try:
                return self.store.resolve_run_id(self.default_run_id, latest=False)
            except KeyError:
                pass
        return self.store.resolve_run_id(None, latest=True)


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], app: DashboardApp):
        self.app = app
        super().__init__(server_address, DashboardRequestHandler)


class DashboardRequestHandler(BaseHTTPRequestHandler):
    server_version = "kfactory-dashboard/1.0"

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/":
                self._serve_file(self._app().static_dir / "index.html")
                return
            if path.startswith("/assets/"):
                rel = path[len("/assets/") :]
                if not rel or ".." in Path(rel).parts:
                    self._send_json({"error": "Invalid asset path."}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._serve_file(self._app().static_dir / rel)
                return
            if path.startswith("/api/"):
                self._serve_api(path=path, query=parse_qs(parsed.query))
                return
            self._send_json({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)
        except KeyError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # pragma: no cover - defensive guard
            logger.exception("Dashboard request failed: %s", exc)
            self._send_json(
                {"error": f"{type(exc).__name__}: {exc}"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _serve_api(self, *, path: str, query: dict[str, list[str]]) -> None:
        app = self._app()
        if path == "/api/runs":
            runs = app.store.list_runs()
            default_run_id = app.default_run_id
            if default_run_id is None and runs:
                default_run_id = str(runs[0]["run_id"])
            self._send_json(
                {
                    "runs": runs,
                    "default_run_id": default_run_id,
                }
            )
            return

        run_id = app.resolve_run_id(_first_query_value(query, "run_id"))

        if path == "/api/overview":
            self._send_json({"run_id": run_id, "overview": app.store.run_overview(run_id)})
            return
        if path == "/api/progression":
            self._send_json({"run_id": run_id, "progression": app.store.progression(run_id)})
            return
        if path == "/api/individuals":
            status = _first_query_value(query, "status")
            island_raw = _first_query_value(query, "island_id")
            island_id = None if island_raw in {None, "", "all"} else int(island_raw)
            q = _first_query_value(query, "q")
            limit = int(_first_query_value(query, "limit") or 80)
            offset = int(_first_query_value(query, "offset") or 0)
            payload = app.store.list_individuals(
                run_id,
                limit=limit,
                offset=offset,
                status=status,
                island_id=island_id,
                query=q,
            )
            self._send_json({"run_id": run_id, **payload})
            return
        if path == "/api/individual":
            individual_id = int(_first_query_value(query, "id") or "0")
            if individual_id <= 0:
                raise ValueError("Provide a valid individual id.")
            detail = app.store.individual_detail(run_id, individual_id)
            self._send_json({"run_id": run_id, **detail})
            return
        if path == "/api/prompt-traces":
            stage = _first_query_value(query, "stage")
            task_type = _first_query_value(query, "task_type")
            status = _first_query_value(query, "status")
            task_id_raw = _first_query_value(query, "task_id")
            individual_id_raw = _first_query_value(query, "individual_id")
            limit = int(_first_query_value(query, "limit") or 40)
            offset = int(_first_query_value(query, "offset") or 0)
            task_id = None
            if task_id_raw not in {None, "", "all"}:
                task_id = int(task_id_raw)
            individual_id = None
            if individual_id_raw not in {None, "", "all"}:
                individual_id = int(individual_id_raw)
            payload = app.store.list_prompt_traces(
                run_id,
                stage=stage,
                task_type=task_type,
                status=status,
                task_id=task_id,
                individual_id=individual_id,
                limit=limit,
                offset=offset,
            )
            self._send_json({"run_id": run_id, **payload})
            return
        if path == "/api/prompt-trace":
            trace_id = int(_first_query_value(query, "id") or "0")
            if trace_id <= 0:
                raise ValueError("Provide a valid prompt trace id.")
            detail = app.store.prompt_trace_detail(run_id, trace_id)
            self._send_json({"run_id": run_id, "trace": detail})
            return
        if path == "/api/sessions":
            limit = int(_first_query_value(query, "limit") or 120)
            payload = app.store.list_sessions(run_id, limit=limit)
            self._send_json({"run_id": run_id, **payload})
            return
        if path == "/api/session-log":
            session_id = int(_first_query_value(query, "session_id") or "0")
            if session_id <= 0:
                raise ValueError("Provide a valid workspace session id.")
            stream = _first_query_value(query, "stream") or "last"
            max_bytes_raw = _first_query_value(query, "max_bytes")
            max_bytes = int(max_bytes_raw) if max_bytes_raw not in {None, ""} else 180_000
            payload = app.store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream=stream,
                max_bytes=max_bytes,
            )
            self._send_json({"run_id": run_id, **payload})
            return

        self._send_json({"error": f"Unknown API endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)

    def _serve_file(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self._send_json({"error": f"File not found: {path.name}"}, status=HTTPStatus.NOT_FOUND)
            return
        data = path.read_bytes()
        content_type, _ = mimetypes.guess_type(str(path))
        if content_type is None:
            if path.suffix == ".js":
                content_type = "application/javascript; charset=utf-8"
            elif path.suffix == ".css":
                content_type = "text/css; charset=utf-8"
            else:
                content_type = "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, payload: dict[str, Any], *, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, indent=None, separators=(",", ":"), sort_keys=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _app(self) -> DashboardApp:
        server = self.server
        if not isinstance(server, DashboardHTTPServer):
            raise RuntimeError("Unexpected server instance.")
        return server.app

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        logger.info("dashboard: " + format, *args)


def _first_query_value(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key) or []
    if not values:
        return None
    value = values[0].strip()
    return value if value else None


def serve_dashboard(
    *,
    runs_root: Path,
    run_id: str | None,
    latest: bool,
    host: str,
    port: int,
) -> None:
    store = DashboardStore(runs_root)
    default_run_id: str | None = None
    try:
        default_run_id = store.resolve_run_id(run_id, latest=latest or not run_id)
    except KeyError:
        default_run_id = run_id

    app = DashboardApp(
        runs_root=runs_root,
        default_run_id=default_run_id,
        prefer_latest=latest,
    )
    server = DashboardHTTPServer((host, int(port)), app=app)
    url = f"http://{host}:{int(port)}/"
    print(f"kfactory dashboard available at {url}")
    if default_run_id:
        print(f"Default run: {default_run_id}")
    else:
        print("No runs were found yet. Start a run, then refresh the dashboard.")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nStopping dashboard server.")
    finally:
        server.server_close()
