from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from kfactory.dashboard import DashboardStore
from kfactory.db import EvolutionDB
from kfactory.models import TaskType


class DashboardStoreTests(unittest.TestCase):
    def test_overview_progression_and_individual_detail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 2)
            parent_id = db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=0,
                status="accepted",
                parent_id=None,
                secondary_parent_id=None,
                backend="codex",
                source_code="print('parent')\n",
                source_hash="parent-hash",
                cycles=120.0,
                correctness_ok=True,
                metadata={"optimize_title": "Parent baseline"},
            )

            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": parent_id},
            )
            session_id = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_1"),
                branch_name="session_1",
                backend="codex",
            )
            logs_dir = run_dir / "logs" / "codex_jsonl"
            logs_dir.mkdir(parents=True, exist_ok=True)
            stdout_log = logs_dir / "sample.stdout.jsonl"
            stderr_log = logs_dir / "sample.stderr.log"
            last_log = run_dir / "logs" / "session_codex-last.txt"
            stdout_log.write_text('{"type":"assistant","role":"assistant","content":"hello"}\n')
            stderr_log.write_text("stderr log line\n")
            last_log.write_text("assistant last message\n")

            accepted_id = db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=0,
                status="accepted",
                parent_id=None,
                secondary_parent_id=None,
                backend="codex",
                source_code="print('ok')\n",
                source_hash="h1",
                cycles=91.5,
                correctness_ok=True,
                metadata={
                    "task_id": task_id,
                    "session_id": "codex-1",
                    "stdout_log": str(stdout_log),
                    "stderr_log": str(stderr_log),
                    "last_message_path": str(last_log),
                },
            )
            db.insert_evaluation(
                run_id=run_id,
                individual_id=accepted_id,
                correct=True,
                cycles=91.5,
                raw={"ok": True, "cycles": 91.5},
            )
            db.update_population_after_accept(
                run_id=run_id,
                island_id=0,
                individual_id=accepted_id,
                cycles=91.5,
                individuals_per_generation=8,
            )
            db.update_run_best(run_id, accepted_id, 91.5)

            db.insert_individual(
                run_id=run_id,
                island_id=1,
                generation=0,
                status="rejected",
                parent_id=accepted_id,
                secondary_parent_id=None,
                backend="local",
                source_code="print('reject')\n",
                source_hash="h2",
                cycles=None,
                correctness_ok=False,
                metadata={"reason": "duplicate candidate"},
            )

            db.finish_workspace_session(
                session_id,
                status="finished",
                kept_for_debug=False,
                backend="codex",
            )

            store = DashboardStore(runs_root)
            runs = store.list_runs()
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["run_id"], run_id)

            overview = store.run_overview(run_id)
            self.assertEqual(overview["run"]["status"], "running")
            self.assertEqual(overview["counts"]["accepted"], 2)
            self.assertEqual(overview["counts"]["rejected"], 1)
            self.assertEqual(len(overview["populations"]), 2)

            progression = store.progression(run_id)
            self.assertEqual(progression["accepted_samples"], 2)
            self.assertEqual(len(progression["run_best_series"]), 2)

            individuals = store.list_individuals(run_id, limit=10, offset=0)
            self.assertEqual(individuals["total"], 3)
            self.assertEqual(len(individuals["items"]), 3)

            detail = store.individual_detail(run_id, accepted_id)
            self.assertEqual(detail["individual"]["id"], accepted_id)
            self.assertIn("stdout", detail["backend_logs"]["available_streams"])

            sessions = store.list_sessions(run_id, limit=10)
            self.assertEqual(len(sessions["items"]), 1)
            self.assertEqual(sessions["items"][0]["id"], session_id)
            self.assertIn("stdout", sessions["items"][0]["backend_logs"]["available_streams"])
            self.assertEqual(sessions["items"][0]["parent_individual"]["id"], parent_id)
            self.assertEqual(sessions["items"][0]["parent_individual"]["cycles"], 120.0)
            self.assertEqual(
                sessions["items"][0]["parent_individual"]["optimize_title"],
                "Parent baseline",
            )

            stdout_payload = store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream="stdout",
            )
            self.assertTrue(stdout_payload["exists"])
            self.assertIn("assistant", stdout_payload["content"])

    def test_read_session_log_supports_full_content_when_max_bytes_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard_full_log"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 1)
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )
            session_id = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_1"),
                branch_name="session_1",
                backend="codex",
            )
            logs_dir = run_dir / "logs" / "codex_jsonl"
            logs_dir.mkdir(parents=True, exist_ok=True)
            stdout_log = logs_dir / "sample.stdout.jsonl"
            content = "A" * 220_000
            stdout_log.write_text(content)

            db.insert_individual(
                run_id=run_id,
                island_id=0,
                generation=0,
                status="accepted",
                parent_id=1,
                secondary_parent_id=None,
                backend="codex",
                source_code="print('ok')\n",
                source_hash="h1",
                cycles=91.5,
                correctness_ok=True,
                metadata={
                    "task_id": task_id,
                    "session_id": "codex-1",
                    "stdout_log": str(stdout_log),
                },
            )

            store = DashboardStore(runs_root)
            default_payload = store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream="stdout",
            )
            self.assertTrue(default_payload["exists"])
            self.assertTrue(default_payload["truncated"])
            self.assertLess(len(default_payload["content"]), len(content))

            full_payload = store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream="stdout",
                max_bytes=0,
            )
            self.assertTrue(full_payload["exists"])
            self.assertFalse(full_payload["truncated"])
            self.assertEqual(full_payload["content"], content)

    def test_session_log_inference_without_individual_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard_inferred_logs"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 1)
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )
            session_id = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_1"),
                branch_name="session_1",
                backend="codex",
            )

            codex_session_id = f"codex-{int(time.time() * 1000)}-deadbeef"
            logs_dir = run_dir / "logs" / "codex_jsonl"
            logs_dir.mkdir(parents=True, exist_ok=True)
            stdout_log = logs_dir / f"{codex_session_id}.stdout.jsonl"
            stderr_log = logs_dir / f"{codex_session_id}.stderr.log"
            last_log = run_dir / "logs" / f"session_{codex_session_id}_last.txt"
            stdout_log.write_text('{"type":"assistant","role":"assistant","content":"hello inferred"}\n')
            stderr_log.write_text("stderr inferred\n")
            last_log.write_text("last inferred message\n")

            store = DashboardStore(runs_root)
            sessions = store.list_sessions(run_id, limit=10)
            self.assertEqual(len(sessions["items"]), 1)
            session_item = sessions["items"][0]
            self.assertEqual(session_item["id"], session_id)
            self.assertTrue(bool(session_item["backend_logs"]["inferred"]))
            self.assertEqual(session_item["backend_logs"]["session_id"], codex_session_id)
            self.assertIn("stdout", session_item["backend_logs"]["available_streams"])
            self.assertIn("last", session_item["backend_logs"]["available_streams"])

            stdout_payload = store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream="stdout",
            )
            self.assertTrue(stdout_payload["exists"])
            self.assertTrue(bool(stdout_payload["inferred"]))
            self.assertEqual(stdout_payload["backend_session_id"], codex_session_id)
            self.assertIn("hello inferred", stdout_payload["content"])

    def test_running_session_without_logs_reports_pending_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard_pending_logs"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 1)
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )
            session_id = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_1"),
                branch_name="session_1",
                backend="codex",
            )

            store = DashboardStore(runs_root)
            payload = store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream="last",
            )
            self.assertFalse(payload["exists"])
            self.assertIn("No log file is available yet", payload["error"])

    def test_inference_does_not_attach_far_old_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard_old_logs_guard"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 1)
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )
            session_id = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_1"),
                branch_name="session_1",
                backend="codex",
            )

            old_ms = int((time.time() - 86_400) * 1000)
            old_codex_session_id = f"codex-{old_ms}-cafebabe"
            logs_dir = run_dir / "logs" / "codex_jsonl"
            logs_dir.mkdir(parents=True, exist_ok=True)
            (logs_dir / f"{old_codex_session_id}.stdout.jsonl").write_text(
                '{"type":"assistant","role":"assistant","content":"old"}\n'
            )

            store = DashboardStore(runs_root)
            sessions = store.list_sessions(run_id, limit=10)
            self.assertEqual(len(sessions["items"]), 1)
            session_item = sessions["items"][0]
            self.assertEqual(session_item["id"], session_id)
            self.assertEqual(session_item["backend_logs"]["available_streams"], [])
            self.assertFalse(bool(session_item["backend_logs"]["inferred"]))

            payload = store.read_session_log(
                run_id,
                workspace_session_id=session_id,
                stream="stdout",
            )
            self.assertFalse(payload["exists"])
            self.assertFalse(bool(payload["inferred"]))

    def test_list_sessions_dedupes_superseded_running_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard_dedupe_running_sessions"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 1)
            task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )

            old_session = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_old"),
                branch_name="session_old",
                backend="codex",
            )
            mid_session = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_mid"),
                branch_name="session_mid",
                backend="codex",
            )
            latest_session = db.start_workspace_session(
                run_id=run_id,
                task_id=task_id,
                worktree_path=str(run_dir / "worktrees" / "session_latest"),
                branch_name="session_latest",
                backend="codex",
            )
            self.assertLess(old_session, mid_session)
            self.assertLess(mid_session, latest_session)

            store = DashboardStore(runs_root)
            sessions = store.list_sessions(run_id, limit=20)
            same_task_rows = [row for row in sessions["items"] if row.get("task_id") == task_id]
            same_task_running_rows = [
                row for row in same_task_rows if str(row.get("workspace_status")) == "running"
            ]
            self.assertEqual(len(same_task_running_rows), 1)
            self.assertEqual(same_task_running_rows[0]["id"], latest_session)

    def test_read_session_log_keeps_unique_inference_across_running_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_dashboard_unique_running_inference"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            db.init_populations(run_id, 2)
            task_a = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )
            task_b = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=1,
                payload={"island_id": 1, "parent_id": 2},
            )

            session_a = db.start_workspace_session(
                run_id=run_id,
                task_id=task_a,
                worktree_path=str(run_dir / "worktrees" / "session_a"),
                branch_name="session_a",
                backend="codex",
            )
            time.sleep(0.01)
            session_b = db.start_workspace_session(
                run_id=run_id,
                task_id=task_b,
                worktree_path=str(run_dir / "worktrees" / "session_b"),
                branch_name="session_b",
                backend="codex",
            )

            now_ms = int(time.time() * 1000)
            codex_sid_a = f"codex-{now_ms}-11111111"
            codex_sid_b = f"codex-{now_ms + 2}-22222222"
            logs_dir = run_dir / "logs" / "codex_jsonl"
            logs_dir.mkdir(parents=True, exist_ok=True)
            (logs_dir / f"{codex_sid_a}.stdout.jsonl").write_text(
                '{"type":"assistant","role":"assistant","content":"alpha"}\n'
            )
            (logs_dir / f"{codex_sid_b}.stdout.jsonl").write_text(
                '{"type":"assistant","role":"assistant","content":"beta"}\n'
            )

            store = DashboardStore(runs_root)
            payload_a = store.read_session_log(
                run_id,
                workspace_session_id=session_a,
                stream="stdout",
            )
            payload_b = store.read_session_log(
                run_id,
                workspace_session_id=session_b,
                stream="stdout",
            )

            self.assertTrue(payload_a["exists"])
            self.assertTrue(payload_b["exists"])
            self.assertTrue(bool(payload_a["inferred"]))
            self.assertTrue(bool(payload_b["inferred"]))
            self.assertNotEqual(payload_a["backend_session_id"], payload_b["backend_session_id"])

    def test_prompt_trace_list_and_detail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_prompt_trace_api"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            optimize_task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
            )
            migrate_task_id = db.enqueue_task(
                run_id=run_id,
                task_type=TaskType.MIGRATE,
                island_id=None,
                payload={"target_version": 2},
            )

            first_trace_id = db.insert_prompt_trace(
                run_id=run_id,
                task_id=optimize_task_id,
                task_type=TaskType.OPTIMIZE.value,
                stage="optimize",
                backend="codex",
                ok=False,
                error="backend failed",
                system_prompt="optimize system",
                user_prompt="optimize user",
                response_text="failed output",
                metadata={"phase": "primary"},
                workspace_session_id=31,
            )
            second_trace_id = db.insert_prompt_trace(
                run_id=run_id,
                task_id=optimize_task_id,
                task_type=TaskType.OPTIMIZE.value,
                stage="optimize",
                backend="local",
                ok=True,
                error="",
                system_prompt="optimize system",
                user_prompt="optimize user",
                response_text="fallback output",
                metadata={"phase": "fallback"},
                workspace_session_id=31,
                individual_id=55,
            )
            migrate_trace_id = db.insert_prompt_trace(
                run_id=run_id,
                task_id=migrate_task_id,
                task_type=TaskType.MIGRATE.value,
                stage="migrate",
                backend="codex",
                ok=True,
                error="",
                system_prompt="migrate system",
                user_prompt="migrate user",
                response_text="[{}]",
                metadata={},
                individual_id=55,
            )
            db.update_prompt_trace_links(second_trace_id, proposal_id=77)

            store = DashboardStore(runs_root)
            listing = store.list_prompt_traces(
                run_id,
                stage="all",
                task_type="all",
                status="all",
                limit=20,
                offset=0,
            )
            self.assertEqual(listing["total"], 3)
            self.assertEqual(listing["stage_counts"]["optimize"], 2)
            self.assertEqual(listing["stage_counts"]["migrate"], 1)
            self.assertEqual(listing["filters"]["stage"], "all")

            optimize_ok = store.list_prompt_traces(
                run_id,
                stage="optimize",
                task_type="all",
                status="ok",
                limit=20,
                offset=0,
            )
            self.assertEqual(optimize_ok["total"], 1)
            self.assertEqual(optimize_ok["items"][0]["id"], second_trace_id)
            self.assertTrue(bool(optimize_ok["items"][0]["ok"]))

            by_individual = store.list_prompt_traces(
                run_id,
                stage="all",
                task_type="all",
                status="all",
                individual_id=55,
                limit=20,
                offset=0,
            )
            returned_ids = {item["id"] for item in by_individual["items"]}
            self.assertEqual(returned_ids, {second_trace_id, migrate_trace_id})

            detail = store.prompt_trace_detail(run_id, second_trace_id)
            self.assertEqual(detail["id"], second_trace_id)
            self.assertEqual(detail["stage"], "optimize")
            self.assertEqual(detail["proposal_id"], 77)
            self.assertEqual(detail["user_prompt"], "optimize user")
            self.assertGreater(detail["response_text_chars"], 0)
            self.assertEqual(detail["metadata"].get("phase"), "fallback")

            with self.assertRaises(KeyError):
                store.prompt_trace_detail(run_id, first_trace_id + 1000)

    def test_prompt_trace_list_handles_missing_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_root = Path(tmp) / "runs"
            run_id = "run_test_prompt_trace_missing_table"
            run_dir = runs_root / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "template_repo").mkdir(parents=True, exist_ok=True)

            db = EvolutionDB(run_dir / "evolution.sqlite")
            db.create_run(
                run_id=run_id,
                config={},
                run_dir=str(run_dir),
                template_repo=str(run_dir / "template_repo"),
                baseline_commit="abc123",
                cycle_seed=123,
                window_size=2,
            )
            with db._connect() as conn:  # type: ignore[attr-defined]
                conn.execute("DROP TABLE IF EXISTS prompt_traces")

            store = DashboardStore(runs_root)
            listing = store.list_prompt_traces(run_id)
            self.assertEqual(listing["total"], 0)
            self.assertEqual(listing["items"], [])
            self.assertEqual(listing["stage_counts"]["all"], 0)
            self.assertEqual(listing["stage_counts"]["optimize"], 0)


if __name__ == "__main__":
    unittest.main()
