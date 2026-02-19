from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from kfactory.db import EvolutionDB
from kfactory.models import TaskType


class EvolutionDBConnectionTests(unittest.TestCase):
    def test_connect_context_returns_usable_connection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")

            with db._connect() as conn:  # type: ignore[attr-defined]
                row = conn.execute("SELECT 1").fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(row[0], 1)

            # Per-thread persistent connection should remain usable across calls.
            with db._connect() as conn2:  # type: ignore[attr-defined]
                row2 = conn2.execute("SELECT 1").fetchone()
                self.assertIsNotNone(row2)
                self.assertEqual(row2[0], 1)
                # Same thread should reuse the same connection.
                self.assertIs(conn, conn2)

    def test_task_queue_summary_counts_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_queue"

            done_opt = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={},
                priority=10,
            )
            pending_opt = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=1,
                payload={},
                priority=10,
                available_at=time.time() + 300.0,
            )
            running_opt2 = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=None,
                payload={},
                priority=5,
            )
            failed_migrate = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.MIGRATE,
                island_id=None,
                payload={},
                priority=7,
                max_attempts=1,
            )
            pending_migrate_now = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.MIGRATE,
                island_id=None,
                payload={"top": True},
                priority=7,
            )

            claimed_done = db.claim_task(run_id, worker_id="worker-0", lease_seconds=30)
            self.assertIsNotNone(claimed_done)
            self.assertEqual(claimed_done.id, done_opt)
            db.complete_task(done_opt)

            claimed_running = db.claim_task(run_id, worker_id="worker-1", lease_seconds=30)
            self.assertIsNotNone(claimed_running)
            self.assertEqual(claimed_running.id, running_opt2)

            claimed_failed = db.claim_task(run_id, worker_id="worker-2", lease_seconds=30)
            self.assertIsNotNone(claimed_failed)
            self.assertEqual(claimed_failed.id, failed_migrate)
            db.fail_task(failed_migrate, "failed")

            summary = {row["type"]: row for row in db.task_queue_summary(run_id)}
            self.assertIn(TaskType.OPTIMIZE.value, summary)
            self.assertIn(TaskType.MIGRATE.value, summary)

            optimize = summary[TaskType.OPTIMIZE.value]
            self.assertEqual(optimize["pending"], 1)
            self.assertEqual(optimize["running"], 1)
            self.assertEqual(optimize["succeeded"], 1)
            self.assertEqual(optimize["failed"], 0)
            self.assertEqual(optimize["next_pending_id"], pending_opt)

            migrate = summary[TaskType.MIGRATE.value]
            self.assertEqual(migrate["failed"], 1)
            self.assertEqual(migrate["pending"], 1)

            head = db.task_queue_head(run_id, now_ts=time.time(), limit=4)
            self.assertGreaterEqual(len(head), 2)
            self.assertEqual(head[0]["id"], pending_migrate_now)
            self.assertTrue(head[0]["claimable"])
            self.assertEqual(head[1]["id"], pending_opt)
            self.assertFalse(head[1]["claimable"])

    def test_claim_task_uses_fifo_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_fifo"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )

            first = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"idx": 1},
                priority=1,
            )
            second = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"idx": 2},
                priority=100,
            )
            third = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"idx": 3},
                priority=50,
            )

            claimed_1 = db.claim_task(run_id, "w1", lease_seconds=60)
            self.assertIsNotNone(claimed_1)
            self.assertEqual(claimed_1.id, first)
            db.complete_task(first)

            claimed_2 = db.claim_task(run_id, "w2", lease_seconds=60)
            self.assertIsNotNone(claimed_2)
            self.assertEqual(claimed_2.id, second)
            db.complete_task(second)

            claimed_3 = db.claim_task(run_id, "w3", lease_seconds=60)
            self.assertIsNotNone(claimed_3)
            self.assertEqual(claimed_3.id, third)

    def test_claim_task_skips_exhausted_attempts(self) -> None:
        """Tasks with attempts >= max_attempts must not be claimed."""
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_exhausted"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"idx": 1},
                priority=1,
                max_attempts=2,
            )
            # Manually set attempts = max_attempts to simulate exhaustion.
            with db._connect() as conn:  # type: ignore[attr-defined]
                conn.execute(
                    "UPDATE tasks SET attempts = max_attempts WHERE id = ?",
                    (task_id,),
                )
            # claim_task should skip this task.
            claimed = db.claim_task(run_id, "w1", lease_seconds=60)
            self.assertIsNone(claimed, "exhausted task should not be claimable")

    def test_recent_optimize_titles_and_telemetry_views(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_telemetry_views"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            seed_id = db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=0,
                status="accepted",
                parent_id=None,
                secondary_parent_id=None,
                backend="baseline",
                source_code="seed\n",
                source_hash="seed_hash",
                cycles=100.0,
                correctness_ok=True,
                metadata={},
            )
            child_a = db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=0,
                status="accepted",
                parent_id=seed_id,
                secondary_parent_id=None,
                backend="codex",
                source_code="a\n",
                source_hash="a_hash",
                cycles=90.0,
                correctness_ok=True,
                metadata={
                    "optimize_title": "Depth-Aware Gather Bypass",
                    "optimize_insights": "Use arithmetic path for shallow rounds.",
                },
            )
            db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=0,
                status="rejected",
                parent_id=seed_id,
                secondary_parent_id=None,
                backend="codex",
                source_code="b\n",
                source_hash="b_hash",
                cycles=None,
                correctness_ok=False,
                metadata={"optimize_output": {"title": "Depth-Aware Gather Bypass"}},
            )
            child_c = db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=1,
                status="accepted",
                parent_id=child_a,
                secondary_parent_id=None,
                backend="codex",
                source_code="c\n",
                source_hash="c_hash",
                cycles=85.0,
                correctness_ok=True,
                metadata={"optimize_title": "Ping-Pong Address Setup Overlap"},
            )

            recent_titles = db.list_recent_optimize_titles(run_id, limit=3)
            self.assertEqual(len(recent_titles), 2)
            self.assertEqual(recent_titles[0]["title"], "Ping-Pong Address Setup Overlap")
            self.assertEqual(recent_titles[1]["title"], "Depth-Aware Gather Bypass")

            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": child_a},
                priority=1,
            )
            claimed = db.claim_task(run_id, "w0", lease_seconds=30)
            self.assertIsNotNone(claimed)
            db.add_task_event(task_id, "claimed", "unit-test")
            db.complete_task(task_id, worker_id="w0")
            db.add_task_event(task_id, "completed", "")

            trace_id = db.insert_prompt_trace(
                run_id=run_id,
                task_id=task_id,
                task_type=TaskType.OPTIMIZE.value,
                stage="optimize",
                backend="codex",
                ok=True,
                error="",
                system_prompt="s",
                user_prompt="u" * 20,
                response_text="r" * 30,
                metadata={"phase": "primary"},
                individual_id=child_c,
            )
            self.assertGreater(trace_id, 0)

            session_finished = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=f"{tmp}/ws1",
                branch_name="branch1",
                backend="codex",
            )
            db.finish_workspace_session(
                session_finished,
                status="finished",
                kept_for_debug=False,
                backend="codex",
            )
            db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=f"{tmp}/ws2",
                branch_name="branch2",
                backend="codex",
            )

            with db._connect() as conn:  # type: ignore[attr-defined]
                run_row = conn.execute(
                    """
                    SELECT
                        accepted_count,
                        rejected_count,
                        optimize_prompt_traces,
                        optimize_claimed_events,
                        optimize_completed_events,
                        workspace_sessions_running,
                        workspace_sessions_finished
                    FROM v_run_telemetry
                    WHERE run_id = ?
                    """,
                    (run_id,),
                ).fetchone()
                task_row = conn.execute(
                    """
                    SELECT claimed_events, completed_events
                    FROM v_optimize_task_telemetry
                    WHERE run_id = ? AND task_id = ?
                    """,
                    (run_id, task_id),
                ).fetchone()

            self.assertIsNotNone(run_row)
            assert run_row is not None
            self.assertEqual(int(run_row["accepted_count"]), 3)
            self.assertEqual(int(run_row["rejected_count"]), 1)
            self.assertEqual(int(run_row["optimize_prompt_traces"]), 1)
            self.assertGreaterEqual(int(run_row["optimize_claimed_events"]), 1)
            self.assertGreaterEqual(int(run_row["optimize_completed_events"]), 1)
            self.assertEqual(int(run_row["workspace_sessions_running"]), 1)
            self.assertEqual(int(run_row["workspace_sessions_finished"]), 1)

            self.assertIsNotNone(task_row)
            assert task_row is not None
            self.assertGreaterEqual(int(task_row["claimed_events"]), 1)
            self.assertGreaterEqual(int(task_row["completed_events"]), 1)

    def test_requeue_running_tasks_resets_inflight_to_pending(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_requeue_running"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            t1 = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"idx": 1},
                priority=1,
            )
            t2 = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.MIGRATE,
                island_id=None,
                payload={"idx": 2},
                priority=1,
            )
            c1 = db.claim_task(run_id, "w1", lease_seconds=600)
            c2 = db.claim_task(run_id, "w2", lease_seconds=600)
            self.assertIsNotNone(c1)
            self.assertIsNotNone(c2)

            changed = db.requeue_running_tasks(run_id)
            self.assertEqual(changed, 2)

            with db._connect() as conn:  # type: ignore[attr-defined]
                rows = conn.execute(
                    "SELECT id,status,worker_id,lease_until,attempts FROM tasks WHERE id IN (?,?) ORDER BY id",
                    (t1, t2),
                ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["status"], "pending")
            self.assertIsNone(rows[0]["worker_id"])
            self.assertIsNone(rows[0]["lease_until"])
            self.assertEqual(rows[0]["attempts"], 0, "requeue should reset attempts to 0")
            self.assertEqual(rows[1]["status"], "pending")
            self.assertIsNone(rows[1]["worker_id"])
            self.assertIsNone(rows[1]["lease_until"])
            self.assertEqual(rows[1]["attempts"], 0, "requeue should reset attempts to 0")

    def test_defer_task_requeues_without_consuming_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_defer_task"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": 1},
                priority=1,
            )
            claimed = db.claim_task(run_id, "w1", lease_seconds=60)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.id, task_id)

            now = time.time()
            changed = db.defer_task(
                task_id,
                delay_seconds=3.0,
                reason="waiting for lineage insights",
            )
            self.assertTrue(changed)

            with db._connect() as conn:  # type: ignore[attr-defined]
                row = conn.execute(
                    "SELECT status, attempts, worker_id, lease_until, available_at, error FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(str(row["status"]), "pending")
            self.assertEqual(int(row["attempts"]), 0)
            self.assertIsNone(row["worker_id"])
            self.assertIsNone(row["lease_until"])
            self.assertGreaterEqual(float(row["available_at"]), now + 2.0)
            self.assertIn("lineage insights", str(row["error"]))

    def test_count_task_events_returns_event_specific_totals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_task_event_counts"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": 1},
                priority=1,
            )
            db.add_task_event(task_id, "deferred_wait_lineage", "first")
            db.add_task_event(task_id, "claimed", "worker-0")
            db.add_task_event(task_id, "deferred_wait_lineage", "second")

            self.assertEqual(db.count_task_events(task_id, "deferred_wait_lineage"), 2)
            self.assertEqual(db.count_task_events(task_id, "claimed"), 1)
            self.assertEqual(db.count_task_events(task_id, "missing"), 0)

    def test_heartbeat_task_honors_max_lease_until(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_heartbeat_deadline"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": 1},
                priority=1,
            )
            claimed = db.claim_task(run_id, "w1", lease_seconds=60)
            self.assertIsNotNone(claimed)
            assert claimed is not None

            deadline = time.time() + 2.0
            db.heartbeat_task(
                task_id,
                "w1",
                lease_seconds=60,
                max_lease_until=deadline,
            )

            with db._connect() as conn:  # type: ignore[attr-defined]
                row = conn.execute(
                    "SELECT lease_until FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            lease_until = float(row["lease_until"])
            self.assertLessEqual(lease_until, deadline + 0.25)

    def test_complete_task_worker_guard_prevents_stale_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_complete_guard"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": 1},
                priority=1,
            )
            claimed = db.claim_task(run_id, "w1", lease_seconds=60)
            self.assertIsNotNone(claimed)

            stale_ok = db.complete_task(task_id, worker_id="w2")
            self.assertFalse(stale_ok)
            with db._connect() as conn:  # type: ignore[attr-defined]
                row = conn.execute(
                    "SELECT status, worker_id FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(str(row["status"]), "running")
            self.assertEqual(str(row["worker_id"]), "w1")

            owner_ok = db.complete_task(task_id, worker_id="w1")
            self.assertTrue(owner_ok)

    def test_task_owned_by_worker_reflects_running_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_owner_check"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": 1},
                priority=1,
            )
            self.assertFalse(db.task_owned_by_worker(task_id, "w1"))
            self.assertIsNotNone(db.claim_task(run_id, "w1", lease_seconds=60))
            self.assertTrue(db.task_owned_by_worker(task_id, "w1"))
            self.assertFalse(db.task_owned_by_worker(task_id, "w2"))
            db.complete_task(task_id, worker_id="w1")
            self.assertFalse(db.task_owned_by_worker(task_id, "w1"))

    def test_fail_and_defer_worker_guard_prevent_stale_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_fail_defer_guard"
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=tmp,
                template_repo=tmp,
                baseline_commit="baseline",
                cycle_seed=123,
                window_size=1,
            )

            fail_task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.MIGRATE,
                island_id=None,
                payload={"p": 1},
                priority=1,
            )
            self.assertIsNotNone(db.claim_task(run_id, "w1", lease_seconds=60))
            stale_fail = db.fail_task(fail_task_id, "boom", worker_id="w2")
            self.assertFalse(stale_fail)
            with db._connect() as conn:  # type: ignore[attr-defined]
                row_fail = conn.execute(
                    "SELECT status, worker_id FROM tasks WHERE id = ?",
                    (fail_task_id,),
                ).fetchone()
            self.assertIsNotNone(row_fail)
            assert row_fail is not None
            self.assertEqual(str(row_fail["status"]), "running")
            self.assertEqual(str(row_fail["worker_id"]), "w1")

            defer_task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": 2},
                priority=1,
            )
            claimed_defer = db.claim_task(run_id, "w3", lease_seconds=60)
            self.assertIsNotNone(claimed_defer)
            stale_defer = db.defer_task(
                defer_task_id,
                delay_seconds=1.0,
                reason="wait",
                worker_id="w4",
            )
            self.assertFalse(stale_defer)
            with db._connect() as conn:  # type: ignore[attr-defined]
                row_defer = conn.execute(
                    "SELECT status, worker_id FROM tasks WHERE id = ?",
                    (defer_task_id,),
                ).fetchone()
            self.assertIsNotNone(row_defer)
            assert row_defer is not None
            self.assertEqual(str(row_defer["status"]), "running")
            self.assertEqual(str(row_defer["worker_id"]), "w3")

    def test_prompt_trace_roundtrip_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = EvolutionDB(Path(tmp) / "evolution.sqlite")
            run_id = "run_prompt_traces"

            trace_primary = db.insert_prompt_trace(
                run_id=run_id,
                task_id=101,
                task_type=TaskType.OPTIMIZE.value,
                stage="optimize",
                backend="codex",
                ok=False,
                error="backend failed",
                system_prompt="system-1",
                user_prompt="user-1",
                response_text="response-1",
                metadata={"phase": "primary"},
                workspace_session_id=501,
            )
            trace_fallback = db.insert_prompt_trace(
                run_id=run_id,
                task_id=101,
                task_type=TaskType.OPTIMIZE.value,
                stage="optimize",
                backend="local",
                ok=True,
                error="",
                system_prompt="system-1",
                user_prompt="user-1",
                response_text="response-fallback",
                metadata={"phase": "fallback"},
                workspace_session_id=501,
            )
            trace_migrate = db.insert_prompt_trace(
                run_id=run_id,
                task_id=102,
                task_type=TaskType.MIGRATE.value,
                stage="migrate",
                backend="codex",
                ok=True,
                error="",
                system_prompt="system-2",
                user_prompt="user-2",
                response_text="response-2",
                metadata={"batch_size": 5},
                individual_id=77,
            )
            db.update_prompt_trace_links(
                trace_fallback,
                individual_id=88,
                workspace_session_id=502,
                proposal_id=7,
            )

            detail = db.get_prompt_trace(run_id, trace_fallback)
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(detail["id"], trace_fallback)
            self.assertTrue(bool(detail["ok"]))
            self.assertEqual(detail["individual_id"], 88)
            self.assertEqual(detail["workspace_session_id"], 502)
            self.assertEqual(detail["proposal_id"], 7)
            self.assertEqual(detail["metadata"].get("phase"), "fallback")

            optimize_ok = db.list_prompt_traces(
                run_id,
                stage="optimize",
                status="ok",
                limit=20,
                offset=0,
            )
            self.assertEqual(optimize_ok["total"], 1)
            self.assertEqual(len(optimize_ok["items"]), 1)
            self.assertEqual(optimize_ok["items"][0]["id"], trace_fallback)

            by_individual = db.list_prompt_traces(
                run_id,
                individual_id=77,
                limit=20,
                offset=0,
            )
            self.assertEqual(by_individual["total"], 1)
            self.assertEqual(by_individual["items"][0]["id"], trace_migrate)
            self.assertEqual(by_individual["stage_counts"].get("migrate"), 1)
            self.assertEqual(by_individual["stage_counts"].get("all"), 1)

            all_rows = db.list_prompt_traces(run_id, limit=20, offset=0)
            self.assertEqual(all_rows["total"], 3)
            returned_ids = [item["id"] for item in all_rows["items"]]
            self.assertIn(trace_primary, returned_ids)
            self.assertIn(trace_fallback, returned_ids)
            self.assertIn(trace_migrate, returned_ids)

    def test_prompt_trace_table_recreated_for_existing_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "evolution.sqlite"
            db = EvolutionDB(db_path)
            with db._connect() as conn:  # type: ignore[attr-defined]
                conn.execute("DROP TABLE IF EXISTS prompt_traces")

            db_reopened = EvolutionDB(db_path)
            trace_id = db_reopened.insert_prompt_trace(
                run_id="run_existing",
                task_id=1,
                task_type=TaskType.OPTIMIZE.value,
                stage="optimize",
                backend="codex",
                ok=True,
                error="",
                system_prompt="sys",
                user_prompt="usr",
                response_text="out",
            )
            detail = db_reopened.get_prompt_trace("run_existing", trace_id)
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(detail["stage"], "optimize")


if __name__ == "__main__":
    unittest.main()
