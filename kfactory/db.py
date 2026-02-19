from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .models import TaskRecord, TaskStatus, TaskType
from .utils import utc_ts


def _decode_metadata_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_optimize_fields_from_metadata(metadata: Any) -> tuple[str, str]:
    data = _decode_metadata_json(metadata)
    title = str(data.get("optimize_title", "")).strip()
    insights = str(data.get("optimize_insights", "")).strip()
    legacy = data.get("optimize_output")
    if isinstance(legacy, dict):
        if not title:
            title = str(legacy.get("title", "")).strip()
        if not insights:
            insights = str(legacy.get("insights", "")).strip()
    return title[:220], insights[:4000]


class EvolutionDB:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._initialize()

    def _get_conn(self) -> sqlite3.Connection:
        """Return a persistent per-thread connection, creating one if needed."""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        self._local.conn = conn
        return conn

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._get_conn()
        with conn:
            yield conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    config_json TEXT NOT NULL,
                    run_dir TEXT NOT NULL,
                    template_repo TEXT NOT NULL,
                    baseline_commit TEXT,
                    cycle_seed INTEGER NOT NULL,
                    window_size INTEGER NOT NULL,
                    window_index INTEGER NOT NULL DEFAULT 0,
                    last_migration_generation INTEGER NOT NULL DEFAULT 0,
                    best_individual_id INTEGER,
                    best_cycles REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS template_repos (
                    run_id TEXT PRIMARY KEY,
                    path TEXT NOT NULL,
                    baseline_commit TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS populations (
                    run_id TEXT NOT NULL,
                    island_id INTEGER NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 0,
                    accepted_in_generation INTEGER NOT NULL DEFAULT 0,
                    best_individual_id INTEGER,
                    best_cycles REAL,
                    PRIMARY KEY (run_id, island_id)
                );

                CREATE TABLE IF NOT EXISTS individuals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    island_id INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    parent_id INTEGER,
                    secondary_parent_id INTEGER,
                    backend TEXT,
                    source_code TEXT NOT NULL,
                    source_hash TEXT NOT NULL,
                    cycles REAL,
                    correctness_ok INTEGER NOT NULL DEFAULT 0,
                    children_generated INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_individuals_run_island
                    ON individuals(run_id, island_id);
                CREATE INDEX IF NOT EXISTS idx_individuals_run_status_cycles
                    ON individuals(run_id, status, cycles);
                CREATE INDEX IF NOT EXISTS idx_individuals_parent
                    ON individuals(run_id, parent_id);

                CREATE TABLE IF NOT EXISTS evaluations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    individual_id INTEGER NOT NULL,
                    correct INTEGER NOT NULL,
                    cycles REAL,
                    raw_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS lineage_edges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    parent_id INTEGER NOT NULL,
                    child_id INTEGER NOT NULL,
                    delta_cycles REAL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lineage_parent ON lineage_edges(run_id, parent_id);
                CREATE INDEX IF NOT EXISTS idx_lineage_child ON lineage_edges(run_id, child_id);

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    island_id INTEGER,
                    priority INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    available_at REAL NOT NULL,
                    lease_until REAL,
                    worker_id TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_claim
                    ON tasks(run_id, status, available_at, priority);

                CREATE TABLE IF NOT EXISTS task_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    event TEXT NOT NULL,
                    message TEXT,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS migrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    source_island INTEGER NOT NULL,
                    target_island INTEGER NOT NULL,
                    source_individual_id INTEGER NOT NULL,
                    migrated_individual_id INTEGER,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS workspace_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    task_id INTEGER NOT NULL,
                    worktree_path TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    backend TEXT,
                    status TEXT NOT NULL,
                    kept_for_debug INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    finished_at REAL
                );

                CREATE TABLE IF NOT EXISTS prompt_traces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    task_id INTEGER,
                    task_type TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    backend TEXT,
                    ok INTEGER NOT NULL,
                    error TEXT,
                    system_prompt TEXT NOT NULL DEFAULT '',
                    user_prompt TEXT NOT NULL DEFAULT '',
                    response_text TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    individual_id INTEGER,
                    workspace_session_id INTEGER,
                    proposal_id INTEGER,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_created
                    ON prompt_traces(run_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_stage_created
                    ON prompt_traces(run_id, stage, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_task
                    ON prompt_traces(run_id, task_id);
                CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_individual
                    ON prompt_traces(run_id, individual_id);
                """
            )
            self._migrate_schema(conn)

    def _table_columns(self, conn: sqlite3.Connection, table_name: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        return {str(r["name"]) for r in rows}

    def _table_exists(self, conn: sqlite3.Connection, table_name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        return row is not None

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        if not self._table_exists(conn, "prompt_traces"):
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS prompt_traces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    task_id INTEGER,
                    task_type TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    backend TEXT,
                    ok INTEGER NOT NULL,
                    error TEXT,
                    system_prompt TEXT NOT NULL DEFAULT '',
                    user_prompt TEXT NOT NULL DEFAULT '',
                    response_text TEXT NOT NULL DEFAULT '',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    individual_id INTEGER,
                    workspace_session_id INTEGER,
                    proposal_id INTEGER,
                    created_at REAL NOT NULL
                );
                """
            )
        prompt_columns = self._table_columns(conn, "prompt_traces")
        if "task_id" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN task_id INTEGER")
        if "task_type" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN task_type TEXT NOT NULL DEFAULT ''")
        if "stage" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN stage TEXT NOT NULL DEFAULT ''")
        if "backend" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN backend TEXT")
        if "ok" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN ok INTEGER NOT NULL DEFAULT 0")
        if "error" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN error TEXT")
        if "system_prompt" not in prompt_columns:
            conn.execute(
                "ALTER TABLE prompt_traces ADD COLUMN system_prompt TEXT NOT NULL DEFAULT ''"
            )
        if "user_prompt" not in prompt_columns:
            conn.execute(
                "ALTER TABLE prompt_traces ADD COLUMN user_prompt TEXT NOT NULL DEFAULT ''"
            )
        if "response_text" not in prompt_columns:
            conn.execute(
                "ALTER TABLE prompt_traces ADD COLUMN response_text TEXT NOT NULL DEFAULT ''"
            )
        if "metadata_json" not in prompt_columns:
            conn.execute(
                "ALTER TABLE prompt_traces ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'"
            )
        if "individual_id" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN individual_id INTEGER")
        if "workspace_session_id" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN workspace_session_id INTEGER")
        if "proposal_id" not in prompt_columns:
            conn.execute("ALTER TABLE prompt_traces ADD COLUMN proposal_id INTEGER")
        if "created_at" not in prompt_columns:
            conn.execute(
                "ALTER TABLE prompt_traces ADD COLUMN created_at REAL NOT NULL DEFAULT 0"
            )
        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_created
                ON prompt_traces(run_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_stage_created
                ON prompt_traces(run_id, stage, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_task
                ON prompt_traces(run_id, task_id);
            CREATE INDEX IF NOT EXISTS idx_prompt_traces_run_individual
                ON prompt_traces(run_id, individual_id);
            """
        )
        self._refresh_telemetry_views(conn)

    def _refresh_telemetry_views(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            DROP VIEW IF EXISTS v_run_telemetry;
            CREATE VIEW v_run_telemetry AS
            WITH
            individual_rollup AS (
                SELECT
                    run_id,
                    SUM(CASE WHEN status = 'accepted' THEN 1 ELSE 0 END) AS accepted_count,
                    SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) AS rejected_count,
                    SUM(CASE WHEN status = 'accepted' AND parent_id IS NOT NULL THEN 1 ELSE 0 END)
                        AS optimize_accepted_count,
                    SUM(CASE WHEN status = 'rejected' AND parent_id IS NOT NULL THEN 1 ELSE 0 END)
                        AS optimize_rejected_count
                FROM individuals
                GROUP BY run_id
            ),
            optimize_task_rollup AS (
                SELECT
                    run_id,
                    SUM(CASE WHEN status IN ('pending', 'running') THEN 1 ELSE 0 END)
                        AS optimize_pending_or_running_tasks,
                    SUM(CASE WHEN attempts > max_attempts THEN 1 ELSE 0 END)
                        AS optimize_tasks_attempts_over_max
                FROM tasks
                WHERE type = 'optimize'
                GROUP BY run_id
            ),
            optimize_event_rollup AS (
                SELECT
                    t.run_id,
                    SUM(CASE WHEN e.event = 'claimed' THEN 1 ELSE 0 END) AS optimize_claimed_events,
                    SUM(CASE WHEN e.event = 'completed' THEN 1 ELSE 0 END) AS optimize_completed_events
                FROM tasks t
                LEFT JOIN task_events e ON e.task_id = t.id
                WHERE t.type = 'optimize'
                GROUP BY t.run_id
            ),
            optimize_prompt_rollup AS (
                SELECT
                    run_id,
                    COUNT(*) AS optimize_prompt_traces,
                    AVG(LENGTH(user_prompt)) AS avg_optimize_user_prompt_chars,
                    AVG(LENGTH(response_text)) AS avg_optimize_response_chars,
                    MAX(LENGTH(user_prompt)) AS max_optimize_user_prompt_chars,
                    MAX(LENGTH(response_text)) AS max_optimize_response_chars
                FROM prompt_traces
                WHERE task_type = 'optimize'
                GROUP BY run_id
            ),
            workspace_rollup AS (
                SELECT
                    run_id,
                    SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END)
                        AS workspace_sessions_running,
                    SUM(CASE WHEN status = 'finished' THEN 1 ELSE 0 END)
                        AS workspace_sessions_finished
                FROM workspace_sessions
                GROUP BY run_id
            )
            SELECT
                r.run_id,
                r.status AS run_status,
                r.best_cycles,
                r.best_individual_id,
                COALESCE(ir.accepted_count, 0) AS accepted_count,
                COALESCE(ir.rejected_count, 0) AS rejected_count,
                COALESCE(ir.optimize_accepted_count, 0) AS optimize_accepted_count,
                COALESCE(ir.optimize_rejected_count, 0) AS optimize_rejected_count,
                COALESCE(otr.optimize_pending_or_running_tasks, 0) AS optimize_pending_or_running_tasks,
                COALESCE(otr.optimize_tasks_attempts_over_max, 0) AS optimize_tasks_attempts_over_max,
                COALESCE(oer.optimize_claimed_events, 0) AS optimize_claimed_events,
                COALESCE(oer.optimize_completed_events, 0) AS optimize_completed_events,
                COALESCE(opr.optimize_prompt_traces, 0) AS optimize_prompt_traces,
                CAST(COALESCE(opr.avg_optimize_user_prompt_chars, 0.0) AS REAL)
                    AS avg_optimize_user_prompt_chars,
                CAST(COALESCE(opr.avg_optimize_response_chars, 0.0) AS REAL)
                    AS avg_optimize_response_chars,
                COALESCE(opr.max_optimize_user_prompt_chars, 0) AS max_optimize_user_prompt_chars,
                COALESCE(opr.max_optimize_response_chars, 0) AS max_optimize_response_chars,
                COALESCE(wr.workspace_sessions_running, 0) AS workspace_sessions_running,
                COALESCE(wr.workspace_sessions_finished, 0) AS workspace_sessions_finished,
                datetime(r.updated_at, 'unixepoch') AS run_updated_at_utc
            FROM runs r
            LEFT JOIN individual_rollup ir ON ir.run_id = r.run_id
            LEFT JOIN optimize_task_rollup otr ON otr.run_id = r.run_id
            LEFT JOIN optimize_event_rollup oer ON oer.run_id = r.run_id
            LEFT JOIN optimize_prompt_rollup opr ON opr.run_id = r.run_id
            LEFT JOIN workspace_rollup wr ON wr.run_id = r.run_id;

            DROP VIEW IF EXISTS v_optimize_task_telemetry;
            CREATE VIEW v_optimize_task_telemetry AS
            SELECT
                t.run_id,
                t.id AS task_id,
                t.island_id,
                CAST(json_extract(t.payload_json, '$.parent_id') AS INTEGER) AS parent_id,
                t.status,
                t.attempts,
                t.max_attempts,
                ROUND(t.updated_at - t.created_at, 3) AS task_age_seconds,
                SUM(CASE WHEN e.event = 'claimed' THEN 1 ELSE 0 END) AS claimed_events,
                SUM(CASE WHEN e.event = 'completed' THEN 1 ELSE 0 END) AS completed_events,
                t.error,
                datetime(t.created_at, 'unixepoch') AS created_at_utc,
                datetime(t.updated_at, 'unixepoch') AS updated_at_utc
            FROM tasks t
            LEFT JOIN task_events e ON e.task_id = t.id
            WHERE t.type = 'optimize'
            GROUP BY t.id;
            """
        )

    def create_run(
        self,
        *,
        run_id: str,
        config: dict[str, Any],
        run_dir: str,
        template_repo: str,
        baseline_commit: str,
        cycle_seed: int,
        window_size: int,
    ) -> None:
        now = utc_ts()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs(
                    run_id, status, config_json, run_dir, template_repo, baseline_commit,
                    cycle_seed, window_size, window_index, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    run_id,
                    "running",
                    json.dumps(config),
                    run_dir,
                    template_repo,
                    baseline_commit,
                    cycle_seed,
                    window_size,
                    now,
                    now,
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO template_repos(run_id, path, baseline_commit, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, template_repo, baseline_commit, now),
            )

    def init_populations(self, run_id: str, num_populations: int) -> None:
        with self._connect() as conn:
            for island_id in range(num_populations):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO populations(run_id, island_id, generation, accepted_in_generation)
                    VALUES (?, ?, 0, 0)
                    """,
                    (run_id, island_id),
                )

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            result = dict(row)
            result["config_json"] = json.loads(result["config_json"])
            return result

    def set_run_status(self, run_id: str, status: str) -> None:
        now = utc_ts()
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status, now, run_id),
            )

    def update_run_best(self, run_id: str, individual_id: int, cycles: float) -> None:
        now = utc_ts()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT best_cycles FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                return
            best = row["best_cycles"]
            if best is None or cycles < best:
                conn.execute(
                    """
                    UPDATE runs
                    SET best_individual_id = ?, best_cycles = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (individual_id, cycles, now, run_id),
                )

    def list_populations(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM populations WHERE run_id = ? ORDER BY island_id",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_population(self, run_id: str, island_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM populations WHERE run_id = ? AND island_id = ?",
                (run_id, island_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Population not found run={run_id} island={island_id}")
            return dict(row)

    def seed_population_best(
        self,
        *,
        run_id: str,
        island_id: int,
        individual_id: int,
        cycles: float | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE populations
                SET best_individual_id = ?, best_cycles = COALESCE(best_cycles, ?)
                WHERE run_id = ? AND island_id = ?
                """,
                (individual_id, cycles, run_id, island_id),
            )

    def accepted_count(self, run_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM individuals WHERE run_id = ? AND status = 'accepted'",
                (run_id,),
            ).fetchone()
            return int(row["c"])

    def insert_individual(
        self,
        *,
        run_id: str,
        island_id: int,
        generation: int,
        status: str,
        parent_id: int | None,
        secondary_parent_id: int | None,
        backend: str | None,
        source_code: str,
        source_hash: str,
        cycles: float | None,
        correctness_ok: bool,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        now = utc_ts()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO individuals(
                    run_id, island_id, generation, status, parent_id, secondary_parent_id,
                    backend, source_code, source_hash, cycles, correctness_ok, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    island_id,
                    generation,
                    status,
                    parent_id,
                    secondary_parent_id,
                    backend,
                    source_code,
                    source_hash,
                    cycles,
                    1 if correctness_ok else 0,
                    json.dumps(metadata or {}),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def insert_evaluation(
        self,
        *,
        run_id: str,
        individual_id: int,
        correct: bool,
        cycles: float | None,
        raw: dict[str, Any],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO evaluations(run_id, individual_id, correct, cycles, raw_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, individual_id, 1 if correct else 0, cycles, json.dumps(raw), utc_ts()),
            )

    def increment_parent_children(self, parent_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE individuals SET children_generated = children_generated + 1 WHERE id = ?",
                (parent_id,),
            )

    def add_lineage_edge(
        self,
        run_id: str,
        parent_id: int,
        child_id: int,
        delta_cycles: float | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO lineage_edges(run_id, parent_id, child_id, delta_cycles, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, parent_id, child_id, delta_cycles, utc_ts()),
            )

    def update_population_after_accept(
        self,
        *,
        run_id: str,
        island_id: int,
        individual_id: int,
        cycles: float,
        individuals_per_generation: int,
    ) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT generation, accepted_in_generation, best_cycles
                FROM populations WHERE run_id = ? AND island_id = ?
                """,
                (run_id, island_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Population not found run={run_id} island={island_id}")
            generation = int(row["generation"])
            accepted = int(row["accepted_in_generation"]) + 1
            generation_advanced = False
            if accepted >= individuals_per_generation:
                generation += 1
                accepted = 0
                generation_advanced = True
            best_cycles = row["best_cycles"]
            if best_cycles is None or cycles < best_cycles:
                best_cycles = cycles
                best_id = individual_id
            else:
                best_id = conn.execute(
                    """
                    SELECT best_individual_id
                    FROM populations WHERE run_id = ? AND island_id = ?
                    """,
                    (run_id, island_id),
                ).fetchone()["best_individual_id"]

            conn.execute(
                """
                UPDATE populations
                SET generation = ?, accepted_in_generation = ?, best_individual_id = ?, best_cycles = ?
                WHERE run_id = ? AND island_id = ?
                """,
                (generation, accepted, best_id, best_cycles, run_id, island_id),
            )
            return {
                "generation": generation,
                "accepted_in_generation": accepted,
                "generation_advanced": generation_advanced,
            }

    def get_window_state(self, run_id: str) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT window_index, window_size FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            idx = int(row["window_index"])
            size = int(row["window_size"])
            return {"window_index": idx, "window_size": size, "upper_generation": (idx + 1) * size}

    def maybe_advance_window(self, run_id: str) -> bool:
        now = utc_ts()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                "SELECT window_index, window_size FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if run is None:
                conn.rollback()
                return False
            window_index = int(run["window_index"])
            window_size = int(run["window_size"])
            upper = (window_index + 1) * window_size
            pop_rows = conn.execute(
                "SELECT generation FROM populations WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            if not pop_rows:
                conn.rollback()
                return False
            if all(int(r["generation"]) >= upper for r in pop_rows):
                conn.execute(
                    """
                    UPDATE runs
                    SET window_index = window_index + 1, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (now, run_id),
                )
                conn.commit()
                return True
            conn.rollback()
            return False

    def get_parent_candidates(self, run_id: str, island_id: int, limit: int = 256) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, cycles, children_generated, generation
                FROM individuals
                WHERE run_id = ? AND island_id = ? AND status = 'accepted' AND cycles IS NOT NULL
                ORDER BY cycles ASC, id DESC
                LIMIT ?
                """,
                (run_id, island_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_individual(self, individual_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM individuals WHERE id = ?", (individual_id,)).fetchone()
            if row is None:
                raise KeyError(f"Individual not found: {individual_id}")
            data = dict(row)
            data["metadata_json"] = json.loads(data["metadata_json"] or "{}")
            return data

    def get_completed_siblings(
        self, run_id: str, parent_id: int, limit: int = 10
    ) -> list[dict[str, Any]]:
        """Return completed siblings (same parent) that have agent_notes in metadata."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, status, cycles, metadata_json
                FROM individuals
                WHERE run_id = ? AND parent_id = ? AND status IN ('accepted', 'rejected')
                    AND json_extract(metadata_json, '$.agent_notes') IS NOT NULL
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (run_id, parent_id, limit),
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["metadata_json"] = json.loads(d["metadata_json"] or "{}")
                result.append(d)
            return result

    def source_hash_exists(self, run_id: str, island_id: int, source_hash: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM individuals
                WHERE run_id = ? AND island_id = ? AND source_hash = ?
                LIMIT 1
                """,
                (run_id, island_id, source_hash),
            ).fetchone()
            return row is not None

    def source_hash_exists_accepted(self, run_id: str, source_hash: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM individuals
                WHERE run_id = ? AND status = 'accepted' AND source_hash = ?
                LIMIT 1
                """,
                (run_id, source_hash),
            ).fetchone()
            return row is not None

    def get_individual_by_source_hash(self, run_id: str, source_hash: str) -> dict[str, Any] | None:
        """Return the first accepted individual matching *source_hash*, or ``None``."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM individuals
                WHERE run_id = ? AND status = 'accepted' AND source_hash = ?
                ORDER BY id ASC LIMIT 1
                """,
                (run_id, source_hash),
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["metadata_json"] = json.loads(data["metadata_json"] or "{}")
            return data

    def get_best_individual(self, run_id: str, island_id: int | None = None) -> dict[str, Any] | None:
        with self._connect() as conn:
            if island_id is None:
                row = conn.execute(
                    """
                    SELECT * FROM individuals
                    WHERE run_id = ? AND status = 'accepted' AND cycles IS NOT NULL
                    ORDER BY cycles ASC, id DESC
                    LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM individuals
                    WHERE run_id = ? AND island_id = ? AND status = 'accepted' AND cycles IS NOT NULL
                    ORDER BY cycles ASC, id DESC
                    LIMIT 1
                    """,
                    (run_id, island_id),
                ).fetchone()
            return dict(row) if row else None

    def get_run_best_cycles(self, run_id: str) -> float | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT best_cycles FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None or row["best_cycles"] is None:
                return None
            return float(row["best_cycles"])

    def get_latest_evaluation(self, run_id: str, individual_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, correct, cycles, raw_json, created_at
                FROM evaluations
                WHERE run_id = ? AND individual_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (run_id, individual_id),
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["raw_json"] = json.loads(data.get("raw_json") or "{}")
            return data

    def list_rejected_individuals(
        self,
        run_id: str,
        *,
        error_prefix: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if error_prefix:
                rows = conn.execute(
                    """
                    SELECT
                        i.id,
                        i.island_id,
                        i.generation,
                        i.parent_id,
                        i.source_code,
                        i.source_hash,
                        i.cycles AS recorded_cycles,
                        i.created_at AS rejected_at,
                        e.correct,
                        e.cycles AS eval_cycles,
                        e.raw_json
                    FROM individuals i
                    JOIN (
                        SELECT individual_id, MAX(id) AS latest_eval_id
                        FROM evaluations
                        WHERE run_id = ?
                        GROUP BY individual_id
                    ) latest
                      ON latest.individual_id = i.id
                    JOIN evaluations e
                      ON e.id = latest.latest_eval_id
                    WHERE i.run_id = ? AND i.status = 'rejected'
                      AND COALESCE(json_extract(e.raw_json, '$.errors[0]'), '') LIKE ?
                    ORDER BY i.id
                    """,
                    (run_id, run_id, f"%{error_prefix}%"),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        i.id,
                        i.island_id,
                        i.generation,
                        i.parent_id,
                        i.source_code,
                        i.source_hash,
                        i.cycles AS recorded_cycles,
                        i.created_at AS rejected_at,
                        e.correct,
                        e.cycles AS eval_cycles,
                        e.raw_json
                    FROM individuals i
                    JOIN (
                        SELECT individual_id, MAX(id) AS latest_eval_id
                        FROM evaluations
                        WHERE run_id = ?
                        GROUP BY individual_id
                    ) latest
                      ON latest.individual_id = i.id
                    JOIN evaluations e
                      ON e.id = latest.latest_eval_id
                    WHERE i.run_id = ? AND i.status = 'rejected'
                    ORDER BY i.id
                    """,
                    (run_id, run_id),
                ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                data = dict(row)
                try:
                    data["raw_json"] = json.loads(data.get("raw_json") or "{}")
                except Exception:
                    data["raw_json"] = {}
                result.append(data)
            return result

    def get_top_individuals(
        self, run_id: str, island_id: int, count: int
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM individuals
                WHERE run_id = ? AND island_id = ? AND status = 'accepted' AND cycles IS NOT NULL
                ORDER BY cycles ASC, id DESC
                LIMIT ?
                """,
                (run_id, island_id, count),
            ).fetchall()
            return [dict(r) for r in rows]

    def enqueue_task(
        self,
        *,
        run_id: str,
        task_type: TaskType,
        island_id: int | None,
        payload: dict[str, Any],
        priority: int = 0,
        max_attempts: int = 3,
        available_at: float | None = None,
    ) -> int:
        now = utc_ts()
        available = available_at if available_at is not None else now
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks(
                    run_id, type, status, island_id, priority, payload_json, attempts,
                    max_attempts, available_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    task_type.value,
                    TaskStatus.PENDING.value,
                    island_id,
                    priority,
                    json.dumps(payload),
                    max_attempts,
                    available,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row else None

    def claim_task(self, run_id: str, worker_id: str, lease_seconds: int) -> TaskRecord | None:
        now = utc_ts()
        lease_until = now + lease_seconds
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM tasks
                WHERE run_id = ? AND status = ? AND available_at <= ?
                      AND attempts < max_attempts
                ORDER BY id ASC
                LIMIT 1
                """,
                (run_id, TaskStatus.PENDING.value, now),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            task_id = int(row["id"])
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?, worker_id = ?, lease_until = ?, attempts = attempts + 1, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (
                    TaskStatus.RUNNING.value,
                    worker_id,
                    lease_until,
                    now,
                    task_id,
                    TaskStatus.PENDING.value,
                ),
            )
            changed = int(cur.rowcount or 0)
            if changed <= 0:
                conn.rollback()
                return None
            conn.commit()

        with self._connect() as conn2:
            row2 = conn2.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row2 is None:
                return None
            return TaskRecord(
                id=int(row2["id"]),
                run_id=str(row2["run_id"]),
                type=TaskType(row2["type"]),
                status=TaskStatus(row2["status"]),
                island_id=row2["island_id"],
                payload=json.loads(row2["payload_json"]),
                attempts=int(row2["attempts"]),
                max_attempts=int(row2["max_attempts"]),
                priority=int(row2["priority"]),
                lease_until=row2["lease_until"],
                worker_id=row2["worker_id"],
            )

    def heartbeat_task(
        self,
        task_id: int,
        worker_id: str,
        lease_seconds: int,
        *,
        max_lease_until: float | None = None,
    ) -> None:
        now = utc_ts()
        lease_until = now + lease_seconds
        if max_lease_until is not None:
            lease_until = min(lease_until, float(max_lease_until))
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET lease_until = ?, updated_at = ?
                WHERE id = ? AND worker_id = ? AND status = ?
                """,
                (lease_until, now, task_id, worker_id, TaskStatus.RUNNING.value),
            )

    def task_owned_by_worker(self, task_id: int, worker_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM tasks
                WHERE id = ? AND worker_id = ? AND status = ?
                LIMIT 1
                """,
                (task_id, worker_id, TaskStatus.RUNNING.value),
            ).fetchone()
            return row is not None

    def complete_task(self, task_id: int, worker_id: str | None = None) -> bool:
        now = utc_ts()
        with self._connect() as conn:
            if worker_id is None:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, lease_until = NULL, worker_id = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (TaskStatus.SUCCEEDED.value, now, task_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, lease_until = NULL, worker_id = NULL, updated_at = ?
                    WHERE id = ? AND worker_id = ? AND status = ?
                    """,
                    (
                        TaskStatus.SUCCEEDED.value,
                        now,
                        task_id,
                        worker_id,
                        TaskStatus.RUNNING.value,
                    ),
                )
            return int(cur.rowcount or 0) > 0

    def fail_task(self, task_id: int, error: str, worker_id: str | None = None) -> bool:
        now = utc_ts()
        owner_worker = worker_id
        with self._connect() as conn:
            if owner_worker is None:
                row = conn.execute(
                    "SELECT attempts, max_attempts FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT attempts, max_attempts
                    FROM tasks
                    WHERE id = ? AND worker_id = ? AND status = ?
                    """,
                    (task_id, owner_worker, TaskStatus.RUNNING.value),
                ).fetchone()
            if row is None:
                return False
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            if attempts < max_attempts:
                status = TaskStatus.PENDING.value
                available_at = now + min(60, attempts * 5)
                lease_until = None
            else:
                status = TaskStatus.FAILED.value
                available_at = now
                lease_until = None
            if owner_worker is None:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, error = ?, available_at = ?, lease_until = ?, worker_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, error[:4000], available_at, lease_until, None, now, task_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, error = ?, available_at = ?, lease_until = ?, worker_id = ?, updated_at = ?
                    WHERE id = ? AND worker_id = ? AND status = ?
                    """,
                    (
                        status,
                        error[:4000],
                        available_at,
                        lease_until,
                        None,
                        now,
                        task_id,
                        owner_worker,
                        TaskStatus.RUNNING.value,
                    ),
                )
            return int(cur.rowcount or 0) > 0

    def defer_task(
        self,
        task_id: int,
        *,
        delay_seconds: float,
        reason: str = "",
        worker_id: str | None = None,
    ) -> bool:
        now = utc_ts()
        available_at = now + max(0.0, float(delay_seconds))
        with self._connect() as conn:
            if worker_id is None:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, error = ?, available_at = ?, lease_until = NULL, worker_id = NULL,
                        attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                        updated_at = ?
                    WHERE id = ? AND status = ?
                    """,
                    (
                        TaskStatus.PENDING.value,
                        reason[:4000],
                        available_at,
                        now,
                        task_id,
                        TaskStatus.RUNNING.value,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE tasks
                    SET status = ?, error = ?, available_at = ?, lease_until = NULL, worker_id = NULL,
                        attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                        updated_at = ?
                    WHERE id = ? AND status = ? AND worker_id = ?
                    """,
                    (
                        TaskStatus.PENDING.value,
                        reason[:4000],
                        available_at,
                        now,
                        task_id,
                        TaskStatus.RUNNING.value,
                        worker_id,
                    ),
                )
            return int(cur.rowcount or 0) > 0

    def add_task_event(self, task_id: int, event: str, message: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO task_events(task_id, event, message, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (task_id, event, message[:4000], utc_ts()),
            )

    def count_task_events(self, task_id: int, event: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM task_events
                WHERE task_id = ? AND event = ?
                """,
                (task_id, event),
            ).fetchone()
            return int(row["c"]) if row is not None else 0

    def requeue_stale_tasks(self, run_id: str) -> int:
        now = utc_ts()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?, worker_id = NULL, lease_until = NULL, available_at = ?, updated_at = ?
                WHERE run_id = ? AND status = ? AND lease_until IS NOT NULL AND lease_until < ?
                """,
                (
                    TaskStatus.PENDING.value,
                    now,
                    now,
                    run_id,
                    TaskStatus.RUNNING.value,
                    now,
                ),
            )
            return int(cur.rowcount or 0)

    def requeue_running_tasks(self, run_id: str) -> int:
        now = utc_ts()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?, worker_id = NULL, lease_until = NULL,
                    attempts = 0, available_at = ?, updated_at = ?
                WHERE run_id = ? AND status = ?
                """,
                (
                    TaskStatus.PENDING.value,
                    now,
                    now,
                    run_id,
                    TaskStatus.RUNNING.value,
                ),
            )
            return int(cur.rowcount or 0)

    def purge_tasks_by_type(self, run_id: str, task_type: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM tasks
                WHERE run_id = ? AND type = ? AND status IN (?, ?)
                """,
                (
                    run_id,
                    task_type,
                    TaskStatus.PENDING.value,
                    TaskStatus.RUNNING.value,
                ),
            )
            return int(cur.rowcount or 0)

    def count_inflight_optimize(self, run_id: str, island_id: int) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM tasks
                WHERE run_id = ? AND type = ? AND island_id = ? AND status IN (?, ?)
                """,
                (
                    run_id,
                    TaskType.OPTIMIZE.value,
                    island_id,
                    TaskStatus.PENDING.value,
                    TaskStatus.RUNNING.value,
                ),
            ).fetchone()
            return int(row["c"])

    def pending_or_running_count(self, run_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c FROM tasks
                WHERE run_id = ? AND status IN (?, ?)
                """,
                (run_id, TaskStatus.PENDING.value, TaskStatus.RUNNING.value),
            ).fetchone()
            return int(row["c"])

    def task_queue_summary(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    type,
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN status = 'running' THEN 1 ELSE 0 END) AS running,
                    SUM(CASE WHEN status = 'succeeded' THEN 1 ELSE 0 END) AS succeeded,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    MIN(CASE WHEN status = 'pending' THEN id END) AS next_pending_id
                FROM tasks
                WHERE run_id = ?
                GROUP BY type
                ORDER BY type ASC
                """,
                (run_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                out.append(
                    {
                        "type": str(row["type"]),
                        "pending": int(row["pending"] or 0),
                        "running": int(row["running"] or 0),
                        "succeeded": int(row["succeeded"] or 0),
                        "failed": int(row["failed"] or 0),
                        "next_pending_id": (
                            int(row["next_pending_id"])
                            if row["next_pending_id"] is not None
                            else None
                        ),
                    }
                )
            return out

    def task_queue_head(
        self,
        run_id: str,
        *,
        now_ts: float | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        now = utc_ts() if now_ts is None else float(now_ts)
        n = max(1, int(limit))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    id,
                    type,
                    island_id,
                    priority,
                    attempts,
                    max_attempts,
                    available_at,
                    CASE WHEN available_at <= ? THEN 1 ELSE 0 END AS claimable
                FROM tasks
                WHERE run_id = ? AND status = 'pending'
                ORDER BY
                    CASE WHEN available_at <= ? THEN 0 ELSE 1 END ASC,
                    CASE WHEN available_at <= ? THEN id ELSE available_at END ASC,
                    id ASC
                LIMIT ?
                """,
                (now, run_id, now, now, n),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                out.append(
                    {
                        "id": int(row["id"]),
                        "type": str(row["type"]),
                        "island_id": row["island_id"],
                        "priority": int(row["priority"] or 0),
                        "attempts": int(row["attempts"] or 0),
                        "max_attempts": int(row["max_attempts"] or 0),
                        "available_at": float(row["available_at"] or 0.0),
                        "claimable": bool(int(row["claimable"] or 0)),
                    }
                )
            return out

    def last_migration_generation(self, run_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT last_migration_generation
                FROM runs WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            return int(row["last_migration_generation"])

    def set_last_migration_generation(self, run_id: str, generation: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET last_migration_generation = ?, updated_at = ? WHERE run_id = ?",
                (generation, utc_ts(), run_id),
            )

    def min_generation(self, run_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MIN(generation) AS g FROM populations WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return int(row["g"] if row and row["g"] is not None else 0)

    def max_population_generation(self, run_id: str) -> int:
        """Return the highest generation across all populations for a run."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(generation), 0) AS gen FROM populations WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            return int(row["gen"])

    def all_populations_reached(self, run_id: str, generation: int) -> bool:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT generation FROM populations WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            if not rows:
                return False
            return all(int(r["generation"]) >= generation for r in rows)

    def get_last_n_accepted(self, run_id: str, n: int) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, island_id, generation, parent_id, cycles, source_hash, source_code, metadata_json
                FROM individuals
                WHERE run_id = ? AND status = 'accepted'
                ORDER BY id DESC
                LIMIT ?
                """,
                (run_id, n),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                item["metadata_json"] = json.loads(item.get("metadata_json") or "{}")
                result.append(item)
            result.reverse()
            return result

    def list_recent_optimize_titles(self, run_id: str, limit: int = 12) -> list[dict[str, Any]]:
        n = max(1, int(limit))
        # Pull more than N rows so we can deduplicate repeated titles while
        # still returning N recent unique entries when possible.
        fetch_n = max(n * 6, n)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, island_id, generation, status, cycles, metadata_json
                FROM individuals
                WHERE run_id = ? AND parent_id IS NOT NULL
                ORDER BY id DESC
                LIMIT ?
                """,
                (run_id, fetch_n),
            ).fetchall()
        out: list[dict[str, Any]] = []
        seen_norm: set[str] = set()
        for row in rows:
            title, _ = _extract_optimize_fields_from_metadata(row["metadata_json"])
            if not title:
                continue
            norm = " ".join(title.lower().split())
            if not norm or norm in seen_norm:
                continue
            seen_norm.add(norm)
            out.append(
                {
                    "individual_id": int(row["id"]),
                    "title": title[:220],
                    "status": str(row["status"]),
                    "cycles": row["cycles"],
                    "island_id": int(row["island_id"]),
                    "generation": int(row["generation"]),
                }
            )
            if len(out) >= n:
                break
        return out

    def start_workspace_session(
        self,
        *,
        run_id: str,
        task_id: int,
        worktree_path: str,
        branch_name: str,
        backend: str | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO workspace_sessions(
                    run_id, task_id, worktree_path, branch_name, backend, status, kept_for_debug, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (run_id, task_id, worktree_path, branch_name, backend, "running", utc_ts()),
            )
            return int(cur.lastrowid)

    def finish_workspace_session(
        self,
        session_id: int,
        *,
        status: str,
        kept_for_debug: bool,
        backend: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE workspace_sessions
                SET status = ?, kept_for_debug = ?, backend = COALESCE(?, backend), finished_at = ?
                WHERE id = ?
                """,
                (status, 1 if kept_for_debug else 0, backend, utc_ts(), session_id),
            )

    def insert_prompt_trace(
        self,
        *,
        run_id: str,
        task_id: int | None,
        task_type: str,
        stage: str,
        backend: str | None,
        ok: bool,
        error: str,
        system_prompt: str,
        user_prompt: str,
        response_text: str,
        metadata: dict[str, Any] | None = None,
        individual_id: int | None = None,
        workspace_session_id: int | None = None,
        proposal_id: int | None = None,
        created_at: float | None = None,
    ) -> int:
        ts = utc_ts() if created_at is None else float(created_at)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO prompt_traces(
                    run_id, task_id, task_type, stage, backend, ok, error, system_prompt,
                    user_prompt, response_text, metadata_json, individual_id,
                    workspace_session_id, proposal_id, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    task_id,
                    task_type,
                    stage,
                    backend,
                    1 if ok else 0,
                    error or "",
                    system_prompt or "",
                    user_prompt or "",
                    response_text or "",
                    json.dumps(metadata or {}),
                    individual_id,
                    workspace_session_id,
                    proposal_id,
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def update_prompt_trace_links(
        self,
        trace_id: int,
        *,
        individual_id: int | None = None,
        workspace_session_id: int | None = None,
        proposal_id: int | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[Any] = []
        if individual_id is not None:
            fields.append("individual_id = ?")
            values.append(int(individual_id))
        if workspace_session_id is not None:
            fields.append("workspace_session_id = ?")
            values.append(int(workspace_session_id))
        if proposal_id is not None:
            fields.append("proposal_id = ?")
            values.append(int(proposal_id))
        if not fields:
            return
        with self._connect() as conn:
            conn.execute(
                f"UPDATE prompt_traces SET {', '.join(fields)} WHERE id = ?",
                (*values, int(trace_id)),
            )

    def list_prompt_traces(
        self,
        run_id: str,
        *,
        limit: int = 40,
        offset: int = 0,
        stage: str | None = None,
        task_type: str | None = None,
        status: str | None = None,
        task_id: int | None = None,
        individual_id: int | None = None,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 300))
        safe_offset = max(0, int(offset))
        where = ["run_id = ?"]
        params: list[Any] = [run_id]

        if stage and stage != "all":
            where.append("stage = ?")
            params.append(stage)
        if task_type and task_type != "all":
            where.append("task_type = ?")
            params.append(task_type)
        if status == "ok":
            where.append("ok = 1")
        elif status == "error":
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
        if task_type and task_type != "all":
            stage_where.append("task_type = ?")
            stage_params.append(task_type)
        if status == "ok":
            stage_where.append("ok = 1")
        elif status == "error":
            stage_where.append("ok = 0")
        if task_id is not None:
            stage_where.append("task_id = ?")
            stage_params.append(int(task_id))
        if individual_id is not None:
            stage_where.append("individual_id = ?")
            stage_params.append(int(individual_id))
        stage_where_sql = " AND ".join(stage_where)

        with self._connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM prompt_traces WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            rows = conn.execute(
                f"""
                SELECT
                    id, run_id, task_id, task_type, stage, backend, ok, error,
                    system_prompt, user_prompt, response_text, metadata_json,
                    individual_id, workspace_session_id, proposal_id, created_at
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
            metadata = _decode_metadata_json(row["metadata_json"])
            items.append(
                {
                    "id": int(row["id"]),
                    "run_id": str(row["run_id"]),
                    "task_id": int(row["task_id"]) if row["task_id"] is not None else None,
                    "task_type": str(row["task_type"]),
                    "stage": str(row["stage"]),
                    "backend": str(row["backend"]) if row["backend"] is not None else None,
                    "ok": bool(int(row["ok"])),
                    "error": str(row["error"] or ""),
                    "system_prompt": str(row["system_prompt"] or ""),
                    "user_prompt": str(row["user_prompt"] or ""),
                    "response_text": str(row["response_text"] or ""),
                    "metadata": metadata,
                    "individual_id": (
                        int(row["individual_id"]) if row["individual_id"] is not None else None
                    ),
                    "workspace_session_id": (
                        int(row["workspace_session_id"])
                        if row["workspace_session_id"] is not None
                        else None
                    ),
                    "proposal_id": int(row["proposal_id"]) if row["proposal_id"] is not None else None,
                    "created_at": float(row["created_at"]),
                }
            )

        stage_counts = {
            str(row["stage"]): int(row["c"])
            for row in stage_rows
            if row["stage"] is not None
        }
        total = int(total_row["c"] if total_row else 0)
        if "all" not in stage_counts:
            stage_counts["all"] = int(sum(stage_counts.values()))
        if stage in {None, "", "all"}:
            stage_counts["all"] = total
        return {
            "items": items,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
            "stage_counts": stage_counts,
        }

    def get_prompt_trace(self, run_id: str, trace_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    id, run_id, task_id, task_type, stage, backend, ok, error,
                    system_prompt, user_prompt, response_text, metadata_json,
                    individual_id, workspace_session_id, proposal_id, created_at
                FROM prompt_traces
                WHERE run_id = ? AND id = ?
                LIMIT 1
                """,
                (run_id, trace_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row["id"]),
            "run_id": str(row["run_id"]),
            "task_id": int(row["task_id"]) if row["task_id"] is not None else None,
            "task_type": str(row["task_type"]),
            "stage": str(row["stage"]),
            "backend": str(row["backend"]) if row["backend"] is not None else None,
            "ok": bool(int(row["ok"])),
            "error": str(row["error"] or ""),
            "system_prompt": str(row["system_prompt"] or ""),
            "user_prompt": str(row["user_prompt"] or ""),
            "response_text": str(row["response_text"] or ""),
            "metadata": _decode_metadata_json(row["metadata_json"]),
            "individual_id": int(row["individual_id"]) if row["individual_id"] is not None else None,
            "workspace_session_id": (
                int(row["workspace_session_id"]) if row["workspace_session_id"] is not None else None
            ),
            "proposal_id": int(row["proposal_id"]) if row["proposal_id"] is not None else None,
            "created_at": float(row["created_at"]),
        }

    def record_migration(
        self,
        *,
        run_id: str,
        source_island: int,
        target_island: int,
        source_individual_id: int,
        migrated_individual_id: int | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO migrations(
                    run_id, source_island, target_island, source_individual_id, migrated_individual_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    source_island,
                    target_island,
                    source_individual_id,
                    migrated_individual_id,
                    utc_ts(),
                ),
            )
