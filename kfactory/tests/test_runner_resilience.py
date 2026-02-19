from __future__ import annotations

import json
import threading
import time
import unittest
from unittest.mock import patch

from kfactory.config import HarnessConfig
from kfactory.models import TaskRecord, TaskStatus, TaskType
from kfactory.runner import EvolutionHarness


class _FakeThread:
    def __init__(self, alive: bool):
        self._alive = bool(alive)

    def is_alive(self) -> bool:
        return self._alive


class _FailingClaimDB:
    def __init__(self, stop_event: threading.Event):
        self.stop_event = stop_event
        self.claim_calls = 0

    def claim_task(self, run_id: str, worker_id: str, lease_seconds: int):
        self.claim_calls += 1
        # Simulate one transient DB failure; worker loop must survive it.
        if self.claim_calls == 1:
            self.stop_event.set()
            raise RuntimeError("transient claim failure")
        return None


class _HeartbeatDB:
    def __init__(self, stop_event: threading.Event):
        self.stop_event = stop_event
        self.claim_calls = 0
        self.heartbeats = 0

    def claim_task(self, run_id: str, worker_id: str, lease_seconds: int):
        self.claim_calls += 1
        if self.claim_calls == 1:
            return TaskRecord(
                id=77,
                run_id=run_id,
                type=TaskType.OPTIMIZE,
                status=TaskStatus.RUNNING,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
                attempts=1,
                max_attempts=2,
                priority=1,
                lease_until=None,
                worker_id=worker_id,
            )
        self.stop_event.set()
        return None

    def heartbeat_task(self, task_id: int, worker_id: str, lease_seconds: int) -> None:
        self.heartbeats += 1

    def complete_task(self, task_id: int) -> None:
        return None

    def add_task_event(self, task_id: int, event: str, message: str = "") -> None:
        return None


class _CompleteTypeErrorDB:
    def __init__(self, stop_event: threading.Event):
        self.stop_event = stop_event
        self.claim_calls = 0
        self.complete_calls = 0
        self.failed_calls = 0

    def claim_task(self, run_id: str, worker_id: str, lease_seconds: int):
        self.claim_calls += 1
        if self.claim_calls == 1:
            return TaskRecord(
                id=88,
                run_id=run_id,
                type=TaskType.OPTIMIZE,
                status=TaskStatus.RUNNING,
                island_id=0,
                payload={"island_id": 0, "parent_id": 1},
                attempts=1,
                max_attempts=2,
                priority=1,
                lease_until=None,
                worker_id=worker_id,
            )
        self.stop_event.set()
        return None

    def complete_task(self, task_id: int, worker_id: str | None = None) -> bool:
        self.complete_calls += 1
        raise TypeError("internal type error")

    def fail_task(self, task_id: int, error: str, worker_id: str | None = None) -> bool:
        self.failed_calls += 1
        return True

    def add_task_event(self, task_id: int, event: str, message: str = "") -> None:
        return None


class RunnerResilienceTests(unittest.TestCase):
    def test_ensure_workers_alive_restarts_missing_and_dead_workers(self) -> None:
        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.config = HarnessConfig(workers=3)
        harness._workers_lock = threading.Lock()
        harness._workers = {
            0: _FakeThread(alive=True),
            1: _FakeThread(alive=False),
        }
        restarted: list[tuple[int, str]] = []
        harness._start_worker_thread = lambda worker_idx, reason="initial": restarted.append(  # type: ignore[method-assign]
            (int(worker_idx), str(reason))
        )

        harness._ensure_workers_alive()

        self.assertEqual(restarted, [(1, "dead"), (2, "missing")])

    def test_worker_loop_survives_claim_exception(self) -> None:
        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_worker_loop"
        harness.config = HarnessConfig(worker_poll_seconds=0.01)
        harness._stop = threading.Event()
        harness.db = _FailingClaimDB(harness._stop)
        idle_details: list[str] = []
        harness._set_worker_idle = lambda worker_id, detail: idle_details.append(detail)  # type: ignore[method-assign]
        harness._safe_add_task_event = lambda *args, **kwargs: None  # type: ignore[method-assign]
        harness._dispatch_task = lambda task: True  # type: ignore[method-assign]

        start = time.monotonic()
        harness._worker_loop(0)
        elapsed = time.monotonic() - start

        self.assertGreaterEqual(harness.db.claim_calls, 1)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(idle_details)

    def test_run_loop_recovers_from_scheduler_exception(self) -> None:
        class _FakeDB:
            def __init__(self) -> None:
                self.statuses: list[str] = []

            def set_run_status(self, run_id: str, status: str) -> None:
                self.statuses.append(status)

        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_loop_recover"
        harness.config = HarnessConfig(scheduler_poll_seconds=0.0)
        harness.db = _FakeDB()
        harness._stop = threading.Event()
        harness._workers_lock = threading.Lock()
        harness._workers = {}
        harness._step_requested = False
        harness._generation_ceiling = None
        harness.resume_mode = False
        harness.initialize = lambda: None  # type: ignore[method-assign]
        harness._start_workers = lambda: None  # type: ignore[method-assign]
        harness._write_state_file = lambda: None  # type: ignore[method-assign]
        harness._is_complete = lambda: False  # type: ignore[method-assign]
        harness._check_no_progress_stop = lambda: None  # type: ignore[method-assign]
        harness._log_config_summary = lambda: None  # type: ignore[method-assign]
        harness._kill_orphaned_agent_processes = lambda: None  # type: ignore[method-assign]

        calls = {"n": 0}

        def _tick() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient scheduler error")
            harness._stop.set()

        harness._scheduler_tick = _tick  # type: ignore[method-assign]

        with patch("kfactory.runner.time.sleep", return_value=None):
            harness.run()

        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(harness.db.statuses[-1], "paused")

    def test_worker_loop_sends_heartbeat_for_long_task(self) -> None:
        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_heartbeat"
        harness.config = HarnessConfig(worker_poll_seconds=0.01, task_lease_seconds=30)
        harness._stop = threading.Event()
        heartbeat_db = _HeartbeatDB(harness._stop)
        harness.db = heartbeat_db
        harness._safe_add_task_event = lambda *args, **kwargs: None  # type: ignore[method-assign]
        harness._heartbeat_interval_seconds = lambda: 0.01  # type: ignore[method-assign]

        def _dispatch(task: TaskRecord) -> bool:
            time.sleep(0.05)
            return True

        harness._dispatch_task = _dispatch  # type: ignore[method-assign]

        harness._worker_loop(0)

        self.assertGreaterEqual(heartbeat_db.heartbeats, 1)

    def test_worker_loop_does_not_mask_internal_typeerror_from_complete(self) -> None:
        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_complete_typeerror"
        harness.config = HarnessConfig(worker_poll_seconds=0.01, task_lease_seconds=30)
        harness._stop = threading.Event()
        db = _CompleteTypeErrorDB(harness._stop)
        harness.db = db
        harness._safe_add_task_event = lambda *args, **kwargs: None  # type: ignore[method-assign]
        harness._dispatch_task = lambda task: True  # type: ignore[method-assign]
        harness._heartbeat_interval_seconds = lambda: 0.01  # type: ignore[method-assign]

        harness._worker_loop(0)

        self.assertEqual(db.complete_calls, 1)
        self.assertEqual(db.failed_calls, 1)

    def test_task_heartbeat_loop_stops_after_max_age(self) -> None:
        class _DB:
            def __init__(self) -> None:
                self.heartbeats = 0

            def heartbeat_task(self, task_id: int, worker_id: str, lease_seconds: int) -> None:
                self.heartbeats += 1

        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.config = HarnessConfig(task_lease_seconds=30)
        harness._stop = threading.Event()
        db = _DB()
        harness.db = db
        harness._heartbeat_interval_seconds = lambda: 0.01  # type: ignore[method-assign]
        harness._max_heartbeat_age_seconds = lambda: 0.03  # type: ignore[method-assign]

        stop_event = threading.Event()
        t = threading.Thread(
            target=harness._task_heartbeat_loop,
            kwargs={
                "task_id": 7,
                "worker_id": "worker-0",
                "stop_event": stop_event,
                "started_at": time.time(),
            },
            daemon=True,
        )
        t.start()
        t.join(timeout=1.0)

        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(db.heartbeats, 1)

    def test_assert_task_owned_raises_when_lease_lost(self) -> None:
        class _DB:
            def task_owned_by_worker(self, task_id: int, worker_id: str) -> bool:
                return False

        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.db = _DB()
        task = TaskRecord(
            id=5,
            run_id="run_test",
            type=TaskType.OPTIMIZE,
            status=TaskStatus.RUNNING,
            island_id=0,
            payload={"island_id": 0, "parent_id": 1},
            attempts=1,
            max_attempts=2,
            priority=1,
            lease_until=None,
            worker_id="worker-1",
        )

        with self.assertRaises(RuntimeError):
            harness._assert_task_owned(task, context="unit_test")

    def test_handle_migrate_raises_when_task_lease_is_lost(self) -> None:
        class _DB:
            def task_owned_by_worker(self, task_id: int, worker_id: str) -> bool:
                return False

        harness = EvolutionHarness.__new__(EvolutionHarness)
        harness.run_id = "run_migrate_owner_guard"
        harness.config = HarnessConfig(num_populations=2)
        harness.db = _DB()

        task = TaskRecord(
            id=303,
            run_id=harness.run_id,
            type=TaskType.MIGRATE,
            status=TaskStatus.RUNNING,
            island_id=None,
            payload={"generation": 1},
            attempts=1,
            max_attempts=2,
            priority=1,
            lease_until=None,
            worker_id="worker-0",
        )

        with self.assertRaises(RuntimeError):
            harness._handle_migrate(task)


if __name__ == "__main__":
    unittest.main()
