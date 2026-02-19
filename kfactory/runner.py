from __future__ import annotations

import difflib
import inspect
import json
import logging
import os
import random
import re
import signal
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backends import ClaudeCliBackend, CodexCliBackend, LocalFallbackBackend
from .config import HarnessConfig
from .context import build_context_pack
from .db import EvolutionDB
from .evaluator import Evaluator, EvaluatorSettings
from .models import TaskRecord, TaskType
from .prompts import PromptStore
from .selection import choose_parent
from .target import source_hash
from .utils import now_iso, short_id, utc_ts
from .workspace import WorkspaceManager

logger = logging.getLogger(__name__)

def default_run_id() -> str:
    return f"run_{time.strftime('%Y%m%d_%H%M%S')}_{short_id()}"


@dataclass
class RuntimeState:
    run_id: str
    started_at: float
    last_progress_at: float
    accepted_count: int = 0
    stop_requested: bool = False


@dataclass

@dataclass(frozen=True)
class OptimizeContextLimits:
    recent_titles_limit: int
    profile: str
    delta_cycles: float | None


class EvolutionHarness:
    def __init__(
        self,
        *,
        repo_root: Path,
        runs_root: Path,
        run_id: str,
        config: HarnessConfig,
        resume: bool,
    ):
        self.repo_root = repo_root.resolve()
        self.runs_root = runs_root.resolve()
        self.run_id = run_id
        self.config = config
        self.resume_mode = resume

        self.workspace = WorkspaceManager(
            self.repo_root,
            self.runs_root,
            source_dir=self.config.resolved_source_dir(self.repo_root),
        )
        self.paths = self.workspace.create_run_paths(run_id)
        self.db = EvolutionDB(self.paths.db_path)
        self.prompts = PromptStore(self.config.resolved_prompts_dir(self.repo_root))
        self.evaluator = Evaluator(
            EvaluatorSettings(
                cycle_seed=self.config.cycle_seed,
                correctness_seeds=self.config.correctness_seeds,
                timeout_seconds=self.config.eval_timeout_seconds,
            )
        )
        self.state = RuntimeState(run_id=run_id, started_at=utc_ts(), last_progress_at=utc_ts())
        self._stop = threading.Event()
        self._workers: dict[int, threading.Thread] = {}
        self._workers_lock = threading.Lock()
        self._lock = threading.Lock()
        # Per-island duplicate-rejection cooldown state.
        # Maps island_id → list of monotonic timestamps of recent consecutive
        # duplicate rejections.  Reset when a non-duplicate result occurs.
        self._island_dup_timestamps: dict[int, list[float]] = {}
        self._island_cooldown_until: dict[int, float] = {}
        # Step-mode: runtime-only generation ceiling (never persisted).
        self._generation_ceiling: int | None = None
        self._step_requested: bool = False
        self._claude_active_count = 0
        self._claude_active_lock = threading.Lock()
        self.backends = self._init_backends()

    def _init_backends(self) -> dict[str, Any]:
        backends: dict[str, Any] = {}
        import shutil

        if shutil.which("codex"):
            backends["codex"] = CodexCliBackend(
                logs_dir=self.paths.logs_dir,
                reasoning=self.config.codex_reasoning,
            )
        if shutil.which("claude"):
            backends["claude"] = ClaudeCliBackend(
                logs_dir=self.paths.logs_dir,
                model=self.config.claude_model,
                reasoning=self.config.claude_reasoning,
            )
        backends["local"] = LocalFallbackBackend()
        return backends

    # ---- Per-island duplicate-rejection cooldown ----------------------------
    # If an island accumulates _DUP_COOLDOWN_THRESHOLD consecutive duplicate
    # rejections within _DUP_COOLDOWN_WINDOW_S seconds, the island is paused
    # for _DUP_COOLDOWN_SECONDS before new tasks are enqueued.  This prevents
    # the spin-loop that occurs when the backend is rate-limited or broken and
    # every call returns the parent code unchanged.
    _DUP_COOLDOWN_THRESHOLD: int = 3
    _DUP_COOLDOWN_WINDOW_S: float = 120.0
    _DUP_COOLDOWN_SECONDS: float = 5.0

    def _ensure_cooldown_state(self) -> None:
        """Lazily initialize cooldown state (supports tests that bypass __init__)."""
        if not hasattr(self, "_island_dup_timestamps"):
            self._island_dup_timestamps = {}
        if not hasattr(self, "_island_cooldown_until"):
            self._island_cooldown_until = {}

    def _record_island_duplicate(self, island_id: int) -> None:
        """Record a duplicate rejection for *island_id* and maybe trigger cooldown."""
        self._ensure_cooldown_state()
        now = time.monotonic()
        lock = getattr(self, "_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            ts = self._island_dup_timestamps.setdefault(island_id, [])
            ts.append(now)
            # Trim to window.
            cutoff = now - self._DUP_COOLDOWN_WINDOW_S
            ts[:] = [t for t in ts if t >= cutoff]
            if len(ts) >= self._DUP_COOLDOWN_THRESHOLD:
                until = now + self._DUP_COOLDOWN_SECONDS
                self._island_cooldown_until[island_id] = until
                ts.clear()
                logger.warning(
                    "island.cooldown island=%s consecutive_dups=%s cooldown_seconds=%s",
                    island_id,
                    self._DUP_COOLDOWN_THRESHOLD,
                    self._DUP_COOLDOWN_SECONDS,
                )
        finally:
            if lock is not None:
                lock.release()

    def _clear_island_duplicate_streak(self, island_id: int) -> None:
        """Reset the duplicate streak for *island_id* (called on non-dup result)."""
        self._ensure_cooldown_state()
        lock = getattr(self, "_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            self._island_dup_timestamps.pop(island_id, None)
        finally:
            if lock is not None:
                lock.release()

    def _island_in_cooldown(self, island_id: int) -> bool:
        """Return True if *island_id* is currently in cooldown."""
        self._ensure_cooldown_state()
        lock = getattr(self, "_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            until = self._island_cooldown_until.get(island_id, 0.0)
            if time.monotonic() < until:
                return True
            self._island_cooldown_until.pop(island_id, None)
            return False
        finally:
            if lock is not None:
                lock.release()

    def _set_worker_idle(self, worker_id: str, *, detail: str) -> None:
        pass

    def _set_worker_claimed(self, worker_id: str, task: TaskRecord) -> None:
        pass

    def _update_population_progress(self, island_id: int, **kwargs: Any) -> None:
        pass

    def initialize(self) -> None:
        if self.resume_mode:
            self._initialize_resume()
        else:
            self._initialize_new_run()

    def _initialize_new_run(self) -> None:
        source_dir = self.config.resolved_source_dir(self.repo_root)
        evaluate_script = self.repo_root / "evaluate.py"
        baseline_commit = self.workspace.bootstrap_template_repo(
            self.paths, source_dir, evaluate_script
        )

        target_path = self.paths.template_repo / self.config.target_filename
        baseline_source = target_path.read_text()
        eval_result = self.evaluator.evaluate(self.paths.template_repo)
        baseline_cycles = float(eval_result.cycles) if eval_result.cycles is not None else 1e12
        if eval_result.cycles is None:
            logger.warning(
                "init.baseline_missing fallback_cycles=%s",
                baseline_cycles,
            )
        # Always source baseline cycles from the initial code evaluation for each new run.
        self.config.baseline_cycles = baseline_cycles
        self.config.save(self.paths.config_path)
        self.db.create_run(
            run_id=self.run_id,
            config=self.config.to_mapping(),
            run_dir=str(self.paths.run_dir),
            template_repo=str(self.paths.template_repo),
            baseline_commit=baseline_commit,
            cycle_seed=self.config.cycle_seed,
            window_size=self.config.generation_window_size,
        )
        self.db.init_populations(self.run_id, self.config.num_populations)
        for island_id in range(self.config.num_populations):
            logger.info(
                "init.population run_id=%s island=%s",
                self.run_id,
                island_id,
            )
            individual_id = self.db.insert_individual(
                run_id=self.run_id,
                island_id=island_id,
                generation=0,
                status="accepted",
                parent_id=None,
                secondary_parent_id=None,
                backend="baseline",
                source_code=baseline_source,
                source_hash=source_hash(baseline_source),
                cycles=baseline_cycles,
                correctness_ok=bool(eval_result.ok),
                metadata={"seeded": True},
            )
            self.db.insert_evaluation(
                run_id=self.run_id,
                individual_id=individual_id,
                correct=bool(eval_result.ok),
                cycles=baseline_cycles,
                raw=eval_result.raw,
            )
            self.db.seed_population_best(
                run_id=self.run_id,
                island_id=island_id,
                individual_id=individual_id,
                cycles=baseline_cycles,
            )
            self.db.update_run_best(self.run_id, individual_id, baseline_cycles)
        self.state.accepted_count = self.db.accepted_count(self.run_id)
        self._write_state_file()

    def _kill_orphaned_agent_processes(self) -> None:
        """Kill agent processes (claude, codex) whose cwd is inside our worktrees dir.

        On resume, the previous runner may have died without cleaning up its
        child processes.  Because ``run_cli`` uses ``start_new_session=True``,
        those orphans survive and may still be writing to worktrees.  We find
        them via ``lsof +D`` on the worktrees directory (works on macOS/Linux
        without psutil) and send SIGTERM, then SIGKILL after a short grace.
        """
        worktrees = self.paths.worktrees_dir
        if not worktrees.exists():
            return
        agent_names = {"claude", "codex"}
        killed: list[int] = []
        try:
            # Use `lsof +D <dir>` to find processes with open files under worktrees.
            result = subprocess.run(
                ["lsof", "+D", str(worktrees)],
                capture_output=True, text=True, timeout=15,
            )
            seen_pids: set[int] = set()
            for line in result.stdout.splitlines()[1:]:  # skip header
                parts = line.split()
                if len(parts) < 2:
                    continue
                cmd_name = parts[0].lower()
                try:
                    pid = int(parts[1])
                except (ValueError, IndexError):
                    continue
                if pid == os.getpid() or pid in seen_pids:
                    continue
                seen_pids.add(pid)
                if any(agent in cmd_name for agent in agent_names):
                    try:
                        os.killpg(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        try:
                            os.kill(pid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError):
                            pass
                    killed.append(pid)
        except FileNotFoundError:
            # lsof not available; fall back to pgrep
            for agent in agent_names:
                try:
                    result = subprocess.run(
                        ["pgrep", "-f", f"{agent}.*{worktrees}"],
                        capture_output=True, text=True, timeout=5,
                    )
                    for line in result.stdout.strip().splitlines():
                        try:
                            pid = int(line.strip())
                        except ValueError:
                            continue
                        if pid == os.getpid():
                            continue
                        try:
                            os.kill(pid, signal.SIGTERM)
                            killed.append(pid)
                        except (ProcessLookupError, PermissionError):
                            pass
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("resume.orphan_scan_failed error=%s", exc)
            return

        if killed:
            # Brief grace period then SIGKILL any survivors.
            time.sleep(2)
            for pid in killed:
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            logger.info("resume.killed_orphans pids=%s", killed)

    def _initialize_resume(self) -> None:
        if not self.paths.db_path.exists():
            raise RuntimeError(f"Run DB does not exist for resume: {self.paths.db_path}")
        run_info = self.db.get_run(self.run_id)
        evaluate_script = self.repo_root / "evaluate.py"
        if evaluate_script.exists():
            shutil.copy2(evaluate_script, self.paths.template_repo / "evaluate.py")
        # Preserve CLI-only overrides before loading saved config.
        cli_force_top = self.config.force_top_parent
        cli_max_prior_attempts = self.config.max_prior_attempts
        cli_backend_weights = self.config.backend_weights
        cli_claude_model = self.config.claude_model
        cli_claude_reasoning = self.config.claude_reasoning
        if self.paths.config_path.exists():
            self.config = HarnessConfig.load(self.paths.config_path)
        else:
            self.config = HarnessConfig.from_mapping(run_info["config_json"])
            self.config.save(self.paths.config_path)
        # Re-apply CLI-only overrides that aren't persisted in the saved config.
        if cli_force_top:
            self.config.force_top_parent = cli_force_top
        if cli_max_prior_attempts != HarnessConfig.max_prior_attempts:
            self.config.max_prior_attempts = cli_max_prior_attempts
        if cli_backend_weights != HarnessConfig().backend_weights:
            self.config.backend_weights = cli_backend_weights
        if cli_claude_model != HarnessConfig.claude_model:
            self.config.claude_model = cli_claude_model
        if cli_claude_reasoning != HarnessConfig.claude_reasoning:
            self.config.claude_reasoning = cli_claude_reasoning
        self.prompts = PromptStore(self.config.resolved_prompts_dir(self.repo_root))
        self.evaluator = Evaluator(
            EvaluatorSettings(
                cycle_seed=self.config.cycle_seed,
                correctness_seeds=self.config.correctness_seeds,
                timeout_seconds=self.config.eval_timeout_seconds,
            )
        )
        self.state.accepted_count = self.db.accepted_count(self.run_id)
        self._kill_orphaned_agent_processes()
        reclaimed = self.db.requeue_running_tasks(self.run_id)
        if reclaimed > 0:
            logger.info("resume.reclaimed running_to_pending=%s", reclaimed)
        purged = self.db.purge_tasks_by_type(self.run_id, "crossover")
        if purged > 0:
            logger.info("resume.purged legacy_crossover=%s", purged)
        if self.config.force_top_parent:
            p = self.db.purge_tasks_by_type(self.run_id, "optimize")
            if p > 0:
                logger.info("resume.purged force_top optimize=%s", p)
        self.db.requeue_stale_tasks(self.run_id)
        self.db.set_run_status(self.run_id, "running")
        self._write_state_file()

    @property
    def _effective_max_generations(self) -> int:
        if self._generation_ceiling is not None:
            return min(self.config.max_generations, self._generation_ceiling)
        return self.config.max_generations

    def _sync_evaluate_script_into_worktree(self, worktree_path: Path) -> None:
        evaluate_script = self.repo_root / "evaluate.py"
        if not evaluate_script.exists():
            logger.warning("eval_sync.missing_evaluator path=%s", evaluate_script)
            return
        try:
            shutil.copy2(evaluate_script, worktree_path / "evaluate.py")
        except Exception as exc:
            logger.warning(
                "eval_sync.failed worktree=%s error=%s",
                worktree_path,
                exc,
            )

    def _log_config_summary(self) -> None:
        """Log key configuration parameters in a structured format."""
        cfg = self.config
        logger.info("=" * 60)
        logger.info("RUN CONFIGURATION")
        logger.info("=" * 60)
        logger.info("Run ID: %s", self.run_id)
        logger.info("")
        logger.info("Parallelism:")
        logger.info("  workers: %d", cfg.workers)
        logger.info("  num_populations: %d", cfg.num_populations)
        logger.info("  optimize_queue_depth_per_island: %d", cfg.optimize_queue_depth_per_island)
        logger.info("")
        logger.info("Evolution:")
        logger.info("  individuals_per_generation: %d", cfg.individuals_per_generation)
        logger.info("  max_generations: %d", cfg.max_generations)
        logger.info("  generation_window_size: %d", cfg.generation_window_size)
        logger.info("  initial_single_task_generations: %d", cfg.initial_single_task_generations)
        logger.info("")
        logger.info("Backend:")
        logger.info("  backend_weights: %s", cfg.backend_weights)
        logger.info("  claude_model: %s", cfg.claude_model)
        logger.info("  claude_reasoning: %s", cfg.claude_reasoning)
        logger.info("  codex_model: %s", cfg.codex_model)
        logger.info("  codex_reasoning: %s", cfg.codex_reasoning)
        logger.info("  max_concurrent_claude: %s", cfg.max_concurrent_claude)
        logger.info("")
        logger.info("Selection:")
        logger.info("  parent_weight_fitness: %.2f", cfg.parent_weight_fitness)
        logger.info("  parent_weight_diversity: %.2f", cfg.parent_weight_diversity)
        logger.info("  parent_softmax_temp: %.2f", cfg.parent_softmax_temp)
        if self.resume_mode:
            best = self.db.get_best_individual(self.run_id)
            logger.info("")
            logger.info("Resume Status:")
            if best is None:
                logger.info("  best_found: none")
            else:
                logger.info(
                    "  best_found: id=%s cycles=%s generation=%s island=%s backend=%s",
                    best["id"],
                    _format_cycles(best.get("cycles")),
                    best.get("generation"),
                    best.get("island_id"),
                    best.get("backend"),
                )
        if self._generation_ceiling is not None:
            logger.info("")
            logger.info("Step Mode:")
            logger.info("  generation_ceiling: %d", self._generation_ceiling)
            logger.info("  effective_max_generations: %d", self._effective_max_generations)
        logger.info("=" * 60)

    def run(self, *, recover: bool = False) -> list[dict]:
        """Run the evolution loop. Returns list of recovered individuals (empty if recover=False)."""
        self.initialize()
        # Resolve step-mode ceiling now that the DB is ready.
        if self._step_requested:
            if self.resume_mode:
                current_max = self.db.max_population_generation(self.run_id)
                self._generation_ceiling = current_max + 1
            else:
                self._generation_ceiling = 1
        recovered = self.recover_worktree_checkpoints() if recover else []
        self._start_workers()
        self._log_config_summary()
        logger.info("run.started run_id=%s", self.run_id)
        try:
            while not self._stop.is_set():
                try:
                    self._scheduler_tick()
                    if self._is_complete():
                        logger.info("run.completed run_id=%s", self.run_id)
                        break
                    self._check_no_progress_stop()
                    time.sleep(self.config.scheduler_poll_seconds)
                except Exception as exc:
                    logger.exception(
                        "run.loop_error recoverable=true error=%s",
                        exc,
                    )
                    time.sleep(max(1.0, float(self.config.scheduler_poll_seconds)))
        except KeyboardInterrupt:
            logger.warning("run.interrupted preserving_state=true")
        finally:
            self._stop.set()
            self._kill_orphaned_agent_processes()
            with self._workers_lock:
                worker_threads = list(self._workers.values())
            for t in worker_threads:
                t.join(timeout=2)
            if self._is_complete():
                self.db.set_run_status(self.run_id, "completed")
            else:
                self.db.set_run_status(self.run_id, "paused")
            self._write_state_file()
        return recovered


    def _start_worker_thread(self, worker_idx: int, *, reason: str = "initial") -> None:
        th = threading.Thread(target=self._worker_loop, args=(worker_idx,), daemon=True)
        th.start()
        with self._workers_lock:
            self._workers[worker_idx] = th
        if reason != "initial":
            logger.warning(
                "worker.restarted worker_id=worker-%s reason=%s",
                worker_idx,
                reason,
            )

    def _start_workers(self) -> None:
        for i in range(self.config.workers):
            self._start_worker_thread(i)

    def _ensure_workers_alive(self) -> None:
        for worker_idx in range(self.config.workers):
            with self._workers_lock:
                existing = self._workers.get(worker_idx)
            if existing is None:
                self._start_worker_thread(worker_idx, reason="missing")
                continue
            if not existing.is_alive():
                self._start_worker_thread(worker_idx, reason="dead")

    def _safe_add_task_event(self, task_id: int, event: str, message: str = "") -> None:
        try:
            self.db.add_task_event(task_id, event, message)
        except Exception as exc:
            logger.warning(
                "task.event_failed task_id=%s event=%s error=%s",
                task_id,
                event,
                exc,
            )

    @staticmethod
    def _db_method_accepts_kwarg(method: Any, kwarg: str) -> bool:
        try:
            sig = inspect.signature(method)
        except (TypeError, ValueError):
            # Be permissive if the callable signature cannot be introspected.
            return True
        params = sig.parameters
        if kwarg in params:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def _call_db_optional_kwarg(
        self,
        method: Any,
        /,
        *args: Any,
        kwarg: str,
        kwarg_value: Any,
        **kwargs: Any,
    ) -> Any:
        call_kwargs = dict(kwargs)
        if self._db_method_accepts_kwarg(method, kwarg):
            call_kwargs[kwarg] = kwarg_value
        return method(*args, **call_kwargs)

    def _assert_task_owned(self, task: TaskRecord, *, context: str) -> None:
        worker_id = str(task.worker_id or "").strip()
        if not worker_id:
            return
        checker = getattr(self.db, "task_owned_by_worker", None)
        if not callable(checker):
            return
        if not bool(checker(task.id, worker_id)):
            raise RuntimeError(
                f"task lease lost before {context}: task_id={task.id} worker_id={worker_id}"
            )

    def _heartbeat_interval_seconds(self) -> float:
        lease = max(1.0, float(self.config.task_lease_seconds))
        return max(5.0, min(30.0, lease / 3.0))

    def _max_heartbeat_age_seconds(self) -> float:
        lease = max(1.0, float(self.config.task_lease_seconds))
        expected_task_budget = (
            max(1.0, float(self.config.agent_timeout_seconds))
            + max(1.0, float(self.config.eval_timeout_seconds))
            + 300.0
        )
        return max(lease, expected_task_budget)

    def _task_heartbeat_loop(
        self,
        *,
        task_id: int,
        worker_id: str,
        stop_event: threading.Event,
        started_at: float,
    ) -> None:
        heartbeat_fn = getattr(self.db, "heartbeat_task", None)
        if not callable(heartbeat_fn):
            return
        interval = self._heartbeat_interval_seconds()
        max_age = self._max_heartbeat_age_seconds()
        heartbeat_deadline = float(started_at) + max_age
        while not self._stop.is_set():
            if stop_event.wait(interval):
                return
            if utc_ts() >= heartbeat_deadline:
                logger.warning(
                    "task.heartbeat_stopped task_id=%s worker_id=%s reason=max_age_exceeded max_age_s=%.1f",
                    task_id,
                    worker_id,
                    max_age,
                )
                return
            try:
                if self._db_method_accepts_kwarg(heartbeat_fn, "max_lease_until"):
                    heartbeat_fn(
                        task_id,
                        worker_id,
                        self.config.task_lease_seconds,
                        max_lease_until=heartbeat_deadline,
                    )
                else:
                    # Backward-compatible fallback for tests or older DB shims.
                    heartbeat_fn(task_id, worker_id, self.config.task_lease_seconds)
            except Exception as exc:
                logger.warning(
                    "task.heartbeat_failed task_id=%s worker_id=%s error=%s",
                    task_id,
                    worker_id,
                    exc,
                )

    def _worker_loop(self, worker_idx: int) -> None:
        worker_id = f"worker-{worker_idx}"
        self._set_worker_idle(worker_id, detail="waiting for task")
        while not self._stop.is_set():
            try:
                task = self.db.claim_task(
                    self.run_id, worker_id=worker_id, lease_seconds=self.config.task_lease_seconds
                )
                if task is None:
                    self._set_worker_idle(
                        worker_id,
                        detail="waiting for task",
                    )
                    time.sleep(self.config.worker_poll_seconds)
                    continue

                self._set_worker_claimed(worker_id, task)
                self._safe_add_task_event(task.id, "claimed", f"by {worker_id}")
                task_started_at = utc_ts()
                heartbeat_stop = threading.Event()
                heartbeat_thread = threading.Thread(
                    target=self._task_heartbeat_loop,
                    kwargs={
                        "task_id": task.id,
                        "worker_id": worker_id,
                        "stop_event": heartbeat_stop,
                        "started_at": task_started_at,
                    },
                    daemon=True,
                )
                heartbeat_thread.start()
                try:
                    task_completed = self._dispatch_task(task)
                    if not task_completed:
                        self._set_worker_idle(
                            worker_id,
                            detail=f"deferred {task.type.value}#{task.id}",
                        )
                        continue
                    complete_fn = getattr(self.db, "complete_task", None)
                    if not callable(complete_fn):
                        raise RuntimeError("db missing complete_task method")
                    completed_result = self._call_db_optional_kwarg(
                        complete_fn,
                        task.id,
                        kwarg="worker_id",
                        kwarg_value=worker_id,
                    )
                    completed = True if completed_result is None else bool(completed_result)
                    if completed:
                        self._safe_add_task_event(task.id, "completed")
                        self._set_worker_idle(
                            worker_id,
                            detail=f"completed {task.type.value}#{task.id}",
                        )
                    else:
                        logger.warning(
                            "task.complete_dropped task_id=%s worker_id=%s reason=lease_lost",
                            task.id,
                            worker_id,
                        )
                        self._safe_add_task_event(
                            task.id,
                            "stale_worker_drop",
                            f"ignored completion from {worker_id} after lease loss",
                        )
                        self._set_worker_idle(
                            worker_id,
                            detail=f"stale completion ignored {task.type.value}#{task.id}",
                        )
                except Exception as exc:
                    msg = f"{type(exc).__name__}: {exc}"
                    logger.exception("task.failed task_id=%s error=%s", task.id, msg)

                    # Sleep for 15 minutes when local fallback can't find parent code block
                    if "local fallback could not find parent code block" in str(exc):
                        sleep_duration = 15 * 60  # 15 minutes in seconds
                        logger.warning(
                            "local_fallback.parent_not_found task_id=%s sleeping_for=%ds",
                            task.id,
                            sleep_duration,
                        )
                        time.sleep(sleep_duration)

                    try:
                        fail_fn = getattr(self.db, "fail_task", None)
                        if not callable(fail_fn):
                            raise RuntimeError("db missing fail_task method")
                        failed_result = self._call_db_optional_kwarg(
                            fail_fn,
                            task.id,
                            msg,
                            kwarg="worker_id",
                            kwarg_value=worker_id,
                        )
                        failed = True if failed_result is None else bool(failed_result)
                    except Exception as fail_exc:
                        logger.exception(
                            "task.fail_persist_error task_id=%s error=%s",
                            task.id,
                            fail_exc,
                        )
                        failed = False
                    if failed:
                        self._safe_add_task_event(task.id, "failed", msg)
                    else:
                        logger.warning(
                            "task.fail_dropped task_id=%s worker_id=%s reason=lease_lost",
                            task.id,
                            worker_id,
                        )
                        self._safe_add_task_event(
                            task.id,
                            "stale_worker_drop",
                            f"ignored failure from {worker_id} after lease loss: {msg[:240]}",
                        )
                    if task.island_id is not None:
                        self._update_population_progress(
                            int(task.island_id),
                            status="failed",
                            mode=task.type.value,
                            child_cycles=None,
                            pct=None,
                            idea=msg,
                        )
                    self._set_worker_idle(
                        worker_id,
                        detail=f"failed {task.type.value}#{task.id}",
                    )
                finally:
                    heartbeat_stop.set()
                    heartbeat_thread.join(timeout=1.0)
            except Exception as loop_exc:
                logger.exception(
                    "worker.loop_error worker_id=%s error=%s",
                    worker_id,
                    loop_exc,
                )
                self._set_worker_idle(
                    worker_id,
                    detail=f"loop error: {type(loop_exc).__name__}",
                )
                time.sleep(max(1.0, float(self.config.worker_poll_seconds)))

    def _dispatch_task(self, task: TaskRecord) -> bool:
        if task.type == TaskType.OPTIMIZE:
            return self._handle_optimize(task)
        if task.type == TaskType.MIGRATE:
            self._handle_migrate(task)
            return True
        raise RuntimeError(f"Unknown task type: {task.type}")

    def _scheduler_tick(self) -> None:
        self._ensure_workers_alive()
        reclaimed = self.db.requeue_stale_tasks(self.run_id)
        if reclaimed > 0:
            logger.warning("scheduler.reclaimed stale_running_to_pending=%s", reclaimed)
        self.db.maybe_advance_window(self.run_id)
        self._enqueue_periodic_tasks()
        self._enqueue_optimize_tasks()
        self._write_state_file()

    def _enqueue_optimize_tasks(self) -> None:
        window = self.db.get_window_state(self.run_id)
        upper = window["upper_generation"]
        for island_id in range(self.config.num_populations):
            # Skip islands in cooldown from consecutive duplicate rejections.
            if self._island_in_cooldown(island_id):
                continue
            pop = self.db.get_population(self.run_id, island_id)
            generation = int(pop["generation"])
            if generation >= self._effective_max_generations:
                continue
            # Generation-window barrier: island cannot move beyond current window.
            if generation >= upper:
                continue
            target_depth = self._target_optimize_queue_depth(generation)
            if target_depth <= 0:
                continue
            inflight = self.db.count_inflight_optimize(self.run_id, island_id)
            while inflight < target_depth:
                self.db.enqueue_task(
                    run_id=self.run_id,
                    task_type=TaskType.OPTIMIZE,
                    island_id=island_id,
                    payload={"island_id": island_id},
                    priority=10,
                    max_attempts=self.config.task_max_attempts,
                )
                inflight += 1

    def _target_optimize_queue_depth(self, generation: int) -> int:
        early_single_task_generations = max(0, int(self.config.initial_single_task_generations))
        if generation < early_single_task_generations:
            return 1
        return max(0, int(self.config.optimize_queue_depth_per_island))

    def _enqueue_periodic_tasks(self) -> None:
        min_generation = self.db.min_generation(self.run_id)
        last_migration = self.db.last_migration_generation(self.run_id)
        if (
            self.config.migration_every_m_generations > 0
            and min_generation > 0
            and min_generation >= last_migration + self.config.migration_every_m_generations
        ):
            self.db.enqueue_task(
                run_id=self.run_id,
                task_type=TaskType.MIGRATE,
                island_id=None,
                payload={"generation": min_generation},
                priority=7,
                max_attempts=self.config.task_max_attempts,
            )
            self.db.set_last_migration_generation(self.run_id, min_generation)

    def _handle_optimize(self, task: TaskRecord) -> bool:
        island_id = int(task.payload["island_id"])
        pop = self.db.get_population(self.run_id, island_id)
        window = self.db.get_window_state(self.run_id)
        if int(pop["generation"]) >= self._effective_max_generations:
            return True
        if int(pop["generation"]) >= int(window["upper_generation"]):
            return True

        # Select parent at execution time for freshest population data
        parent_id = task.payload.get("parent_id")
        if parent_id is not None:
            parent_id = int(parent_id)
        else:
            candidates = self.db.get_parent_candidates(self.run_id, island_id)
            if not candidates:
                return True  # no candidates, skip
            if self.config.force_top_parent:
                candidates = candidates[: self.config.force_top_parent]
            parent = choose_parent(
                candidates,
                weight_fitness=self.config.parent_weight_fitness,
                weight_diversity=self.config.parent_weight_diversity,
                softmax_temp=self.config.parent_softmax_temp,
            )
            parent_id = int(parent["id"])
            self.db.increment_parent_children(parent_id)

        parent = self.db.get_individual(parent_id)
        parent_cycles = _coerce_cycles(parent.get("cycles"))
        context_limits = _select_optimize_context_limits(
            db=self.db,
            config=self.config,
            parent=parent,
            parent_cycles=parent_cycles,
        )
        logger.debug(
            "mutate.context_limits task_id=%s island=%s profile=%s delta_cycles=%s recent_titles_limit=%s",
            task.id,
            island_id,
            context_limits.profile,
            _format_cycles(context_limits.delta_cycles),
            context_limits.recent_titles_limit,
        )
        context_pack = build_context_pack(
            self.db,
            run_id=self.run_id,
            parent_id=parent_id,
            recent_titles_limit=context_limits.recent_titles_limit,
        )
        context_payload = json.loads(context_pack)
        recent_optimize_titles = context_payload.get("recent_optimize_titles", [])
        if not isinstance(recent_optimize_titles, list):
            recent_optimize_titles = []
        parent_optimize_title = _extract_optimize_title_from_metadata(parent.get("metadata_json"))
        parent_optimize_title_for_prompt = parent_optimize_title or "(none)"

        logger.info(
            "mutate.start task_id=%s island=%s generation=%s parent_id=%s parent_cycles=%s",
            task.id,
            island_id,
            int(pop["generation"]),
            parent_id,
            _format_cycles(parent_cycles),
        )
        self._update_population_progress(
            island_id,
            status="running",
            mode="optimize",
            parent_cycles=parent_cycles,
            child_cycles=None,
            pct=None,
            idea=f"parent={parent_id} task={task.id}",
        )

        return self._execute_optimize_in_worktree(
            task=task,
            island_id=island_id,
            parent_id=parent_id,
            parent=parent,
            parent_cycles=parent_cycles,
            context_payload=context_payload,
            context_limits=context_limits,
            pop=pop,
            prompt_base_name="optimize",
            extra_prompt_values={},
            extra_metadata={},
            parent_optimize_title=parent_optimize_title,
            recent_optimize_titles=recent_optimize_titles,
        )

    def _execute_optimize_in_worktree(
        self,
        *,
        task: TaskRecord,
        island_id: int,
        parent_id: int,
        parent: dict,
        parent_cycles: float | None,
        context_payload: dict,
        context_limits: OptimizeContextLimits,
        pop: dict,
        prompt_base_name: str,
        extra_prompt_values: dict[str, str],
        extra_metadata: dict[str, Any],
        parent_optimize_title: str | None = None,
        recent_optimize_titles: list | None = None,
    ) -> bool:
        if parent_optimize_title is None:
            parent_optimize_title = _extract_optimize_title_from_metadata(parent.get("metadata_json"))
        parent_optimize_title_for_prompt = parent_optimize_title or "(none)"
        if recent_optimize_titles is None:
            recent_optimize_titles = context_payload.get("recent_optimize_titles", [])
            if not isinstance(recent_optimize_titles, list):
                recent_optimize_titles = []

        context_pack = json.dumps(context_payload, indent=2, sort_keys=True)

        target_rel = self.config.target_filename
        worktree_path, branch = self.workspace.create_worktree(self.paths, task.id)
        kept_for_debug = False
        backend_name: str | None = None
        candidate_idea = ""
        optimize_output = {"title": "", "insights": ""}
        source_recovered_from: str | None = None
        prompt_trace_ids: list[int] = []

        backend = self._choose_backend(prefer_generation=True)
        backend_name = backend.name

        session_id = self.db.start_workspace_session(
            run_id=self.run_id,
            task_id=task.id,
            worktree_path=str(worktree_path),
            branch_name=branch,
            backend=backend_name,
        )
        try:
            target_path = worktree_path / target_rel
            template_text = target_path.read_text()
            parent_text = self._materialize_source(str(parent["source_code"]), template_text)
            target_path.write_text(parent_text)

            parent_metadata = parent.get("metadata_json", {})
            # Always write fresh progress.md
            _write_note_templates(
                worktree_path,
                run_id=self.run_id,
                island_id=island_id,
                parent_id=parent_id,
            )
            # Also inject parent notes to parent_session.md if available
            parent_notes = (
                parent_metadata.get("agent_notes")
                if isinstance(parent_metadata, dict)
                else None
            )
            if isinstance(parent_notes, dict) and parent_notes:
                _inject_parent_notes(worktree_path, parent_notes)

            # Inject notes from prior attempts on this parent
            if self.config.max_prior_attempts > 0:
                prior_attempts = self.db.get_completed_siblings(
                    self.run_id, parent_id, limit=self.config.max_prior_attempts
                )
                if prior_attempts:
                    logger.info(
                        "mutate.prior_attempts injected %d attempt(s) for parent %d",
                        len(prior_attempts), parent_id,
                    )
                    _inject_prior_attempts(worktree_path, prior_attempts)

            parent_scripts = (
                parent_metadata.get("analysis_scripts")
                if isinstance(parent_metadata, dict)
                else None
            )
            if isinstance(parent_scripts, dict) and parent_scripts:
                _inject_parent_analysis_scripts(worktree_path, parent_scripts)

            recent_titles_context = json.dumps(
                {"recent_optimize_titles": recent_optimize_titles},
                indent=2,
                sort_keys=True,
            )
            prompt_values = {
                "RUN_ID": self.run_id,
                "ISLAND_ID": str(island_id),
                "PARENT_ID": str(parent_id),
                "PARENT_OPTIMIZE_TITLE": parent_optimize_title_for_prompt,
                "RECENT_OPTIMIZE_TITLES_CONTEXT": recent_titles_context,
                "CONTEXT_PACK": context_pack,
                "PARENT_CODE": parent_text,
            }
            prompt_values.update(extra_prompt_values)
            system_prompt, user_prompt = self._render_prompt_pair(
                prompt_base_name, prompt_values, backend_name=backend_name
            )

            model_name = self._model_for_backend(backend, optimize=True)
            backend_started = time.monotonic()
            result, trace_id = self._run_backend_with_prompt_trace(
                task=task,
                stage=prompt_base_name,
                backend=backend,
                cwd=worktree_path,
                timeout_s=self._timeout_for_backend(backend),
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                metadata={"phase": "primary"},
                workspace_session_id=session_id,
                model=model_name,
            )
            prompt_trace_ids.append(trace_id)
            logger.debug(
                "mutate.backend_done task_id=%s island=%s backend=%s model=%s elapsed=%.2fs ok=%s",
                task.id,
                island_id,
                backend_name,
                model_name,
                max(0.0, time.monotonic() - backend_started),
                result.ok,
            )
            primary_backend_name = backend_name
            primary_failure_reason = ""
            if (not result.ok) and self.config.enable_local_fallback:
                primary_failure_reason = (result.error or "backend failed").strip()
                logger.warning(
                    "mutate.backend_fallback task_id=%s backend=%s reason=%s",
                    task.id,
                    primary_backend_name,
                    primary_failure_reason[:500],
                )
                self.db.add_task_event(
                    task.id,
                    "backend_fallback",
                    f"{primary_backend_name} -> local: {primary_failure_reason[:800]}",
                )
                fallback = self.backends["local"]
                model_name = self._model_for_backend(fallback, optimize=True)
                result, fallback_trace_id = self._run_backend_with_prompt_trace(
                    task=task,
                    stage=prompt_base_name,
                    backend=fallback,
                    cwd=worktree_path,
                    timeout_s=10,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    metadata={
                        "phase": "fallback",
                        "fallback_from": primary_backend_name,
                        "fallback_reason": primary_failure_reason,
                    },
                    workspace_session_id=session_id,
                    model=model_name,
                )
                prompt_trace_ids.append(fallback_trace_id)
                result.metadata["fallback_from"] = primary_backend_name
                result.metadata["fallback_reason"] = primary_failure_reason
                backend_name = fallback.name
            if not result.ok:
                recovered_source, recovered_from = _recover_candidate_source_from_session(
                    worktree_path=worktree_path,
                    target_rel=target_rel,
                    template_text=template_text,
                    parent_text=parent_text,
                    materialize_source=self._materialize_source,
                )
                if recovered_source is None:
                    raise RuntimeError(result.error or "backend failed")
                target_path.write_text(recovered_source)
                source_recovered_from = recovered_from
                self.db.add_task_event(
                    task.id,
                    "source_recovered",
                    f"recovered from {recovered_from} after backend failure",
                )
                logger.warning(
                    "mutate.source_recovered task_id=%s island=%s from=%s backend=%s reason=%s",
                    task.id,
                    island_id,
                    recovered_from,
                    backend_name,
                    (result.error or "backend failed")[:240],
                )
            optimize_output = _parse_optimize_output_contract(result.raw_output)
            candidate_idea = optimize_output.get("title", "") or _extract_candidate_idea(
                result.raw_output
            )
            if not candidate_idea and source_recovered_from:
                candidate_idea = f"recovered from {source_recovered_from}"
            if candidate_idea:
                self._update_population_progress(
                    island_id,
                    mode=f"optimize/{backend_name}",
                    idea=candidate_idea,
                )
            title_conflict = _find_title_novelty_conflict(
                candidate_idea,
                parent_title=parent_optimize_title,
                recent_titles=recent_optimize_titles,
            )
            if title_conflict is not None:
                conflict_scope, conflict_title = title_conflict
                kept_for_debug = True
                self._assert_task_owned(task, context="record_rejected_non_novel_title")
                self._record_rejected_candidate(
                    island_id=island_id,
                    generation=int(pop["generation"]),
                    parent_id=parent_id,
                    parent_cycles=parent_cycles,
                    backend_name=backend_name,
                    model_name=model_name,
                    candidate_source=None,
                    reason=(
                        f"non-novel optimize title matched {conflict_scope}: "
                        f"{conflict_title[:220]}"
                    ),
                    metadata_patch=_optimize_output_metadata_patch(optimize_output),
                    backend_metadata=result.metadata,
                    task_id=task.id,
                    prompt_trace_ids=prompt_trace_ids,
                    workspace_session_id=session_id,
                    worktree_path=worktree_path,
                )
                return True

            candidate_file_text = target_path.read_text()
            if candidate_file_text == parent_text and result.extracted_code:
                candidate_file_text = self._materialize_source(result.extracted_code, parent_text)
                target_path.write_text(candidate_file_text)
            elif candidate_file_text == parent_text:
                recovered_source, recovered_from = _recover_candidate_source_from_session(
                    worktree_path=worktree_path,
                    target_rel=target_rel,
                    template_text=template_text,
                    parent_text=parent_text,
                    materialize_source=self._materialize_source,
                )
                if recovered_source is not None:
                    candidate_file_text = recovered_source
                    target_path.write_text(candidate_file_text)
                    source_recovered_from = recovered_from
                    self.db.add_task_event(
                        task.id,
                        "source_recovered",
                        f"recovered from {recovered_from} because backend returned no code",
                    )
                    logger.info(
                        "mutate.source_recovered task_id=%s island=%s from=%s backend=%s reason=no_extracted_code",
                        task.id,
                        island_id,
                        recovered_from,
                        backend_name,
                    )
                    if not candidate_idea:
                        candidate_idea = f"recovered from {recovered_from}"

            changed_files = self._changed_tracked_files(worktree_path)
            def _is_allowed_change(path):
                return path == target_rel or path.startswith("analysis_scripts/")
            if any(not _is_allowed_change(path) for path in changed_files):
                kept_for_debug = True
                self._assert_task_owned(task, context="record_rejected_outside_target")
                self._record_rejected_candidate(
                    island_id=island_id,
                    generation=int(pop["generation"]),
                    parent_id=parent_id,
                    parent_cycles=parent_cycles,
                    backend_name=backend_name,
                    model_name=model_name,
                    candidate_source=None,
                    reason=f"changes outside target file: {sorted(changed_files)}",
                    metadata_patch=_optimize_output_metadata_patch(optimize_output),
                    backend_metadata=result.metadata,
                    task_id=task.id,
                    prompt_trace_ids=prompt_trace_ids,
                    workspace_session_id=session_id,
                    worktree_path=worktree_path,
                )
                return True

            candidate_source = candidate_file_text
            candidate_hash = source_hash(candidate_source)
            if candidate_hash == parent["source_hash"] or self.db.source_hash_exists(
                self.run_id, island_id, candidate_hash
            ):
                self._assert_task_owned(task, context="record_rejected_duplicate")
                self._record_rejected_candidate(
                    island_id=island_id,
                    generation=int(pop["generation"]),
                    parent_id=parent_id,
                    parent_cycles=parent_cycles,
                    backend_name=backend_name,
                    model_name=model_name,
                    candidate_source=candidate_source,
                    reason="duplicate candidate",
                    metadata_patch=_optimize_output_metadata_patch(optimize_output),
                    backend_metadata=result.metadata,
                    task_id=task.id,
                    prompt_trace_ids=prompt_trace_ids,
                    workspace_session_id=session_id,
                    worktree_path=worktree_path,
                )
                self._record_island_duplicate(island_id)
                return True

            # Non-duplicate result — reset the consecutive duplicate streak.
            self._clear_island_duplicate_streak(island_id)

            self._sync_evaluate_script_into_worktree(worktree_path)
            eval_result = self.evaluator.evaluate(worktree_path)
            status = "accepted" if eval_result.ok and eval_result.cycles is not None else "rejected"

            # -- Checkpoint fallback: if the target file fails evaluation but
            # a checkpoint exists (either extracted by the backend from
            # checkpoint.py or still on disk), try evaluating that instead.
            if status == "rejected":
                fallback_sources: list[tuple[str, str]] = []
                if result.extracted_code:
                    try:
                        fb_src = self._materialize_source(result.extracted_code, template_text)
                        if fb_src != parent_text:
                            fallback_sources.append(("extracted_code", fb_src))
                    except Exception:
                        pass
                checkpoint_path = worktree_path / "checkpoint.py"
                if checkpoint_path.exists():
                    try:
                        cp_raw = checkpoint_path.read_text()
                        if cp_raw.strip():
                            cp_src = self._materialize_source(cp_raw, template_text)
                            if cp_src != parent_text and not any(s == cp_src for _, s in fallback_sources):
                                fallback_sources.append(("checkpoint.py", cp_src))
                    except Exception:
                        pass

                for fb_label, fb_source in fallback_sources:
                    fb_hash = source_hash(fb_source)
                    if fb_hash == parent["source_hash"] or self.db.source_hash_exists(
                        self.run_id, island_id, fb_hash
                    ):
                        continue
                    target_path.write_text(fb_source)
                    fb_eval = self.evaluator.evaluate(worktree_path)
                    if fb_eval.ok and fb_eval.cycles is not None:
                        logger.info(
                            "mutate.checkpoint_fallback task_id=%s island=%s from=%s cycles=%s",
                            task.id, island_id, fb_label, fb_eval.cycles,
                        )
                        eval_result = fb_eval
                        candidate_source = fb_source
                        candidate_hash = fb_hash
                        source_recovered_from = fb_label
                        status = "accepted"
                        break

            metadata: dict[str, Any] = {"task_id": task.id, "backend_result_ok": result.ok}
            metadata.update(_optimize_output_metadata_patch(optimize_output))
            if result.metadata:
                metadata.update(result.metadata)
            if source_recovered_from:
                metadata["source_recovered_from"] = source_recovered_from
            metadata.update(extra_metadata)
            captured_notes = _capture_agent_notes(worktree_path)
            if captured_notes:
                metadata["agent_notes"] = captured_notes
            if status == "accepted":
                captured_scripts = _capture_analysis_scripts(worktree_path)
                if captured_scripts:
                    metadata["analysis_scripts"] = captured_scripts
            self._assert_task_owned(task, context="persist_optimize_result")
            individual_id = self.db.insert_individual(
                run_id=self.run_id,
                island_id=island_id,
                generation=int(pop["generation"]),
                status=status,
                parent_id=parent_id,
                secondary_parent_id=None,
                backend=backend_name,
                source_code=candidate_source,
                source_hash=candidate_hash,
                cycles=eval_result.cycles,
                correctness_ok=eval_result.ok,
                metadata=metadata,
            )
            for trace_id in prompt_trace_ids:
                self.db.update_prompt_trace_links(
                    trace_id,
                    individual_id=individual_id,
                    workspace_session_id=session_id,
                )
            self.db.insert_evaluation(
                run_id=self.run_id,
                individual_id=individual_id,
                correct=eval_result.ok,
                cycles=eval_result.cycles,
                raw=eval_result.raw,
            )
            child_cycles = _coerce_cycles(eval_result.cycles)
            pct_value = _compute_pct(parent_cycles, child_cycles)
            self._update_population_progress(
                island_id,
                status=status,
                mode=f"optimize/{backend_name or '-'}",
                parent_cycles=parent_cycles,
                child_cycles=child_cycles,
                pct=pct_value,
                idea=(
                    candidate_idea
                    or f"individual={individual_id} parent={parent_id} status={status}"
                ),
            )
            _delta = (parent_cycles - child_cycles) if parent_cycles is not None and child_cycles is not None else None
            logger.info(
                "mutate.done task=%s, isl=%s, gen=%s, p_id=%s, p_cycles=%s, ind_id=%s, cycles=%s, pct=%s, delta=%s",
                task.id,
                island_id,
                int(pop["generation"]),
                parent_id,
                _format_cycles(parent_cycles),
                individual_id,
                _format_cycles(child_cycles),
                _format_pct(parent_cycles, child_cycles),
                _format_cycles(_delta),
            )

            if status == "accepted" and eval_result.cycles is not None:
                delta = (
                    float(eval_result.cycles) - float(parent_cycles)
                    if parent_cycles is not None
                    else None
                )
                self.db.add_lineage_edge(self.run_id, parent_id, individual_id, delta)
                self.db.update_population_after_accept(
                    run_id=self.run_id,
                    island_id=island_id,
                    individual_id=individual_id,
                    cycles=float(eval_result.cycles),
                    individuals_per_generation=self.config.individuals_per_generation,
                )
                self.db.update_run_best(self.run_id, individual_id, float(eval_result.cycles))
                self.db.maybe_advance_window(self.run_id)
                with self._lock:
                    self.state.accepted_count += 1
                    self.state.last_progress_at = utc_ts()
            else:
                kept_for_debug = True
            return True
        finally:
            self.db.finish_workspace_session(
                session_id,
                status="finished",
                kept_for_debug=kept_for_debug and self.config.keep_failed_worktrees,
                backend=backend_name,
            )
            if (
                self.config.cleanup_successful_worktrees
                and not kept_for_debug
                and self.paths.worktrees_dir.exists()
            ):
                self.workspace.remove_worktree(self.paths, worktree_path)

    def _record_rejected_candidate(
        self,
        *,
        island_id: int,
        generation: int,
        parent_id: int,
        parent_cycles: float | None,
        backend_name: str | None,
        model_name: str | None = None,
        candidate_source: str | None,
        reason: str,
        metadata_patch: dict[str, Any] | None = None,
        backend_metadata: dict[str, Any] | None = None,
        task_id: int | None = None,
        prompt_trace_ids: list[int] | None = None,
        workspace_session_id: int | None = None,
        worktree_path: Path | None = None,
    ) -> int:
        code = candidate_source or "# invalid candidate\n"
        metadata = {"reason": reason}
        if task_id is not None:
            metadata["task_id"] = int(task_id)
        if metadata_patch:
            metadata.update(metadata_patch)
        if backend_metadata:
            metadata.update(backend_metadata)
        if worktree_path is not None:
            captured_notes = _capture_agent_notes(worktree_path)
            if captured_notes:
                metadata["agent_notes"] = captured_notes
        individual_id = self.db.insert_individual(
            run_id=self.run_id,
            island_id=island_id,
            generation=generation,
            status="rejected",
            parent_id=parent_id,
            secondary_parent_id=None,
            backend=backend_name,
            source_code=code,
            source_hash=source_hash(code),
            cycles=None,
            correctness_ok=False,
            metadata=metadata,
        )
        task_token = "unknown" if task_id is None else str(int(task_id))
        logger.info(
            "mutate.done task=%s, isl=%s, gen=%s, p_id=%s, p_cycles=%s, ind_id=%s, cycles=REJECTED, pct=-, delta=-, reason=%s",
            task_token,
            island_id,
            generation,
            parent_id,
            _format_cycles(parent_cycles),
            individual_id,
            reason,
        )
        self._update_population_progress(
            island_id,
            status="rejected",
            mode=f"optimize/{backend_name or '-'}",
            parent_cycles=parent_cycles,
            child_cycles=None,
            pct=None,
            idea=reason,
        )
        for trace_id in prompt_trace_ids or []:
            self.db.update_prompt_trace_links(
                trace_id,
                individual_id=individual_id,
                workspace_session_id=workspace_session_id,
            )
        return individual_id

    def _handle_migrate(self, task: TaskRecord) -> None:
        num = self.config.num_populations
        logger.info(
            "migrate.start task_id=%s populations=%s migration_count=%s",
            task.id,
            num,
            self.config.migration_count,
        )
        self._assert_task_owned(task, context="persist_migration")
        duplicates = 0
        migrated = 0
        for source_island in range(num):
            target_island = (source_island + 1) % num
            migrants = self.db.get_top_individuals(
                self.run_id, source_island, self.config.migration_count
            )
            template_text = (self.paths.template_repo / self.config.target_filename).read_text()
            for migrant in migrants:
                self._assert_task_owned(task, context="persist_migration")
                code = self._materialize_source(str(migrant["source_code"]), template_text)
                h = source_hash(code)
                migrant_cycles = _coerce_cycles(migrant.get("cycles"))
                if self.db.source_hash_exists(self.run_id, target_island, h):
                    duplicates += 1
                    self.db.record_migration(
                        run_id=self.run_id,
                        source_island=source_island,
                        target_island=target_island,
                        source_individual_id=int(migrant["id"]),
                        migrated_individual_id=None,
                    )
                    self._update_population_progress(
                        target_island,
                        status="skipped",
                        mode="migrate",
                        parent_cycles=migrant_cycles,
                        child_cycles=None,
                        pct=None,
                        idea=f"duplicate hash from i{source_island} parent={int(migrant['id'])}",
                    )
                    continue
                pop = self.db.get_population(self.run_id, target_island)
                new_id = self.db.insert_individual(
                    run_id=self.run_id,
                    island_id=target_island,
                    generation=int(pop["generation"]),
                    status="accepted",
                    parent_id=int(migrant["id"]),
                    secondary_parent_id=None,
                    backend="migration",
                    source_code=code,
                    source_hash=h,
                    cycles=float(migrant["cycles"]) if migrant["cycles"] is not None else None,
                    correctness_ok=True,
                    metadata={"migration": True, "from_island": source_island},
                )
                self.db.add_lineage_edge(self.run_id, int(migrant["id"]), new_id, 0.0)
                if migrant["cycles"] is not None:
                    self.db.update_population_after_accept(
                        run_id=self.run_id,
                        island_id=target_island,
                        individual_id=new_id,
                        cycles=float(migrant["cycles"]),
                        individuals_per_generation=self.config.individuals_per_generation,
                    )
                    self.db.update_run_best(self.run_id, new_id, float(migrant["cycles"]))
                self._update_population_progress(
                    target_island,
                    status="accepted",
                    mode="migrate",
                    parent_cycles=migrant_cycles,
                    child_cycles=migrant_cycles,
                    pct=(0.0 if migrant_cycles is not None else None),
                    idea=f"migrated from i{source_island} parent={int(migrant['id'])}",
                )
                self.db.record_migration(
                    run_id=self.run_id,
                    source_island=source_island,
                    target_island=target_island,
                    source_individual_id=int(migrant["id"]),
                    migrated_individual_id=new_id,
                )
                migrated += 1
        self.db.maybe_advance_window(self.run_id)
        logger.info(
            "migrate.finish task_id=%s migrated=%s duplicates=%s",
            task.id,
            migrated,
            duplicates,
        )

    def _render_prompt_pair(
        self,
        prompt_base_name: str,
        values: dict[str, str],
        backend_name: str | None = None,
    ) -> tuple[str, str]:
        system_prompt = self.prompts.render_optional_for_backend(
            f"{prompt_base_name}_system.md", values, backend=backend_name
        )
        user_name = f"{prompt_base_name}_user.md"
        # Try backend-prefixed user prompt first, then generic, then legacy.
        if backend_name and self.prompts.exists(f"{backend_name}_{user_name}"):
            user_prompt = self.prompts.render(f"{backend_name}_{user_name}", values)
        elif self.prompts.exists(user_name):
            user_prompt = self.prompts.render(user_name, values)
        else:
            # Backward compatibility for older prompt naming.
            user_prompt = self.prompts.render(f"{prompt_base_name}.md", values)
        return system_prompt, user_prompt

    def _record_prompt_trace(
        self,
        *,
        task: TaskRecord,
        stage: str,
        backend_name: str | None,
        ok: bool,
        error: str,
        system_prompt: str,
        user_prompt: str,
        response_text: str,
        metadata: dict[str, Any] | None = None,
        individual_id: int | None = None,
        workspace_session_id: int | None = None,
        proposal_id: int | None = None,
    ) -> int:
        return self.db.insert_prompt_trace(
            run_id=self.run_id,
            task_id=task.id,
            task_type=task.type.value,
            stage=stage,
            backend=backend_name,
            ok=ok,
            error=error,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_text=response_text,
            metadata=metadata,
            individual_id=individual_id,
            workspace_session_id=workspace_session_id,
            proposal_id=proposal_id,
        )

    def _run_backend_with_prompt_trace(
        self,
        *,
        task: TaskRecord,
        stage: str,
        backend: Any,
        cwd: Path,
        timeout_s: int,
        system_prompt: str,
        user_prompt: str,
        metadata: dict[str, Any] | None = None,
        individual_id: int | None = None,
        workspace_session_id: int | None = None,
        proposal_id: int | None = None,
        model: str | None = None,
    ) -> tuple[Any, int]:
        is_claude = getattr(backend, "name", "") == "claude"
        try:
            result = backend.run(
                user_prompt=user_prompt,
                system_prompt=system_prompt,
                cwd=cwd,
                timeout_s=timeout_s,
                model=model,
            )
        finally:
            if is_claude and self.config.max_concurrent_claude is not None:
                with self._claude_active_lock:
                    self._claude_active_count = max(0, self._claude_active_count - 1)
        trace_metadata = dict(metadata or {})
        if getattr(result, "metadata", None):
            trace_metadata["backend_metadata"] = result.metadata
        trace_id = self._record_prompt_trace(
            task=task,
            stage=stage,
            backend_name=str(getattr(backend, "name", "") or ""),
            ok=bool(getattr(result, "ok", False)),
            error=str(getattr(result, "error", "") or ""),
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response_text=str(getattr(result, "raw_output", "") or ""),
            metadata=trace_metadata,
            individual_id=individual_id,
            workspace_session_id=workspace_session_id,
            proposal_id=proposal_id,
        )
        return result, trace_id

    def _model_for_backend(self, backend: Any, *, optimize: bool = False) -> str:
        """Return the appropriate model name for the given backend."""
        name = getattr(backend, "name", "")
        if name == "codex":
            return self.config.codex_model
        if name == "claude":
            return self.config.claude_model
        return ""

    def _timeout_for_backend(self, backend: Any) -> int:
        """Return the agent timeout in seconds for the given backend."""
        name = getattr(backend, "name", "")
        if name == "codex":
            return self.config.codex_agent_timeout_seconds
        return self.config.agent_timeout_seconds

    def _choose_backend(self, *, prefer_generation: bool) -> Any:
        weights = dict(self.config.backend_weights)

        # Respect max_concurrent_claude cap: exclude claude when at capacity.
        max_claude = self.config.max_concurrent_claude
        if max_claude is not None and "claude" in weights:
            with self._claude_active_lock:
                if self._claude_active_count >= max_claude:
                    weights.pop("claude", None)

        candidates: list[tuple[Any, float]] = []
        for name, weight in weights.items():
            backend = self.backends.get(name)
            if backend is None:
                continue
            if weight <= 0:
                continue
            candidates.append((backend, float(weight)))
        if not candidates:
            return self.backends["local"]
        backends, values = zip(*candidates)
        chosen = random.choices(backends, weights=values, k=1)[0]

        # Track Claude concurrency.
        if getattr(chosen, "name", "") == "claude" and max_claude is not None:
            with self._claude_active_lock:
                self._claude_active_count += 1

        return chosen

    def _looks_like_full_source(self, text: str) -> bool:
        markers = [
            "from problem import",
            "class KernelBuilder",
            "if __name__ == \"__main__\":",
        ]
        return all(marker in text for marker in markers)

    def _materialize_source(self, candidate: str, template_text: str) -> str:
        del template_text
        candidate_text = candidate.rstrip() + "\n"
        return candidate_text

    def _changed_tracked_files(self, worktree_path: Path) -> set[str]:
        try:
            proc = subprocess.run(
                ["git", "diff", "--name-only"],
                cwd=str(worktree_path),
                text=True,
                capture_output=True,
                timeout=20,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("git diff timed out while checking candidate changes")
        if proc.returncode != 0:
            raise RuntimeError(f"git diff failed: {proc.stderr.strip()}")
        changed = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
        return changed

    def _check_no_progress_stop(self) -> None:
        if self.config.stop_on_no_progress_seconds <= 0:
            return
        if utc_ts() - self.state.last_progress_at >= self.config.stop_on_no_progress_seconds:
            logger.warning("run.no_progress_timeout stopping=true")
            self._stop.set()

    def _is_complete(self) -> bool:
        if not self.db.all_populations_reached(self.run_id, self._effective_max_generations):
            return False
        return self.db.pending_or_running_count(self.run_id) == 0

    def recover_worktree_checkpoints(self) -> list[dict]:
        """Scan worktrees for checkpoints from incomplete tasks, evaluate, and inject as individuals."""
        worktrees_dir = self.paths.worktrees_dir
        if not worktrees_dir.exists():
            logger.info("recover.skip reason=no_worktrees_dir")
            return []

        target_rel = self.config.target_filename
        template_text = (self.paths.template_repo / target_rel).read_text()
        recovered: list[dict] = []

        worktree_dirs = sorted(d for d in worktrees_dir.iterdir() if d.is_dir())
        logger.info("recover.scan worktrees=%s", len(worktree_dirs))

        for idx, worktree_dir in enumerate(worktree_dirs):
            # Parse task_id from directory name: session_{task_id}
            match = re.match(r"session_(\d+)", worktree_dir.name)
            if not match:
                continue
            task_id = int(match.group(1))
            logger.info("recover.checking [%s/%s] task_id=%s dir=%s", idx + 1, len(worktree_dirs), task_id, worktree_dir.name)

            # Look up the task - skip if already succeeded
            task_row = self.db.get_task(task_id)
            if task_row is not None and task_row["status"] == "succeeded":
                logger.info("recover.skip task_id=%s reason=already_succeeded", task_id)
                continue
            if task_row is not None and task_row["type"] != "optimize":
                logger.info("recover.skip task_id=%s reason=not_optimize_type type=%s", task_id, task_row["type"])
                continue

            # Get parent info from payload, or infer from baseline.py hash
            if task_row is not None:
                payload = json.loads(task_row["payload_json"])
                parent_id = payload.get("parent_id")
                island_id = payload.get("island_id")
            else:
                # Orphan worktree: task row missing from DB. Infer parent
                # by hashing baseline.py and matching against accepted individuals.
                baseline_path = worktree_dir / "baseline.py"
                if not baseline_path.exists():
                    logger.info("recover.skip task_id=%s reason=orphan_no_baseline", task_id)
                    continue
                try:
                    baseline_text = self._materialize_source(baseline_path.read_text(), template_text)
                except Exception:
                    logger.info("recover.skip task_id=%s reason=orphan_baseline_unreadable", task_id)
                    continue
                baseline_hash = source_hash(baseline_text)
                parent_row = self.db.get_individual_by_source_hash(self.run_id, baseline_hash)
                if parent_row is None:
                    logger.info("recover.skip task_id=%s reason=orphan_parent_not_found hash=%s", task_id, baseline_hash[:16])
                    continue
                parent_id = parent_row["id"]
                island_id = parent_row["island_id"]
                logger.info("recover.orphan_inferred task_id=%s parent_id=%s island_id=%s", task_id, parent_id, island_id)

            if parent_id is None or island_id is None:
                logger.info("recover.skip task_id=%s reason=missing_parent_or_island parent_id=%s island_id=%s", task_id, parent_id, island_id)
                continue

            try:
                parent = self.db.get_individual(parent_id)
            except KeyError:
                logger.info("recover.skip task_id=%s reason=parent_not_in_db parent_id=%s", task_id, parent_id)
                continue
            parent_metadata = parent.get("metadata_json", {})
            parent_notes = (
                parent_metadata.get("agent_notes")
                if isinstance(parent_metadata, dict)
                else None
            )

            parent_text = self._materialize_source(str(parent["source_code"]), template_text)

            # Collect candidates: checkpoint.py first, then target file as fallback.
            checkpoint_path = worktree_dir / "checkpoint.py"
            target_path = worktree_dir / target_rel
            candidates: list[tuple[str, str]] = []  # (label, materialized_source)
            for label, path in [("checkpoint.py", checkpoint_path), (target_rel, target_path)]:
                if not path.exists():
                    continue
                try:
                    raw = path.read_text()
                except Exception:
                    continue
                if not raw.strip():
                    continue
                try:
                    materialized = self._materialize_source(raw, template_text)
                except Exception:
                    continue
                if materialized == parent_text:
                    continue
                candidates.append((label, materialized))

            if not candidates:
                logger.info("recover.skip task_id=%s reason=no_valid_candidates", task_id)
                continue

            # Try each candidate until one passes evaluation.
            accepted = False
            eval_result = None
            recovered_from = None
            captured_notes: dict[str, str] | None = None
            for candidate_label, candidate_source in candidates:
                # Dedup check — source already captured, just mark task done.
                candidate_hash = source_hash(candidate_source)
                if self.db.source_hash_exists(self.run_id, island_id, candidate_hash):
                    logger.info("recover.skip task_id=%s source=%s reason=duplicate_hash", task_id, candidate_label)
                    if task_row is not None:
                        self.db.complete_task(task_id)
                    accepted = True
                    if isinstance(parent_notes, dict) and parent_notes:
                        captured_notes = parent_notes
                    break

                # Write candidate to target file for evaluation
                (worktree_dir / target_rel).write_text(candidate_source)

                # Fast submission test only for checkpoint recovery.
                self._sync_evaluate_script_into_worktree(worktree_dir)
                logger.info("recover.evaluating task_id=%s source=%s", task_id, candidate_label)
                eval_result = self.evaluator.evaluate(worktree_dir, timeout_seconds=30)
                if not eval_result.ok or eval_result.cycles is None:
                    logger.info(
                        "recover.eval_failed task_id=%s source=%s ok=%s cycles=%s error=%s",
                        task_id, candidate_label, eval_result.ok, eval_result.cycles, eval_result.error,
                    )
                    continue  # try next candidate

                # This candidate passed — use it.
                recovered_from = candidate_label
                captured_notes = _capture_agent_notes(worktree_dir)
                if captured_notes is None and isinstance(parent_notes, dict) and parent_notes:
                    captured_notes = parent_notes
                accepted = True
                break

            if not accepted or eval_result is None:
                continue

            # Insert as accepted individual
            pop = self.db.get_population(self.run_id, island_id)
            generation = int(pop["generation"])
            parent_cycles = parent["cycles"]
            metadata = {
                "task_id": task_id,
                "recovered_from": recovered_from,
                "recovery_method": "worktree_checkpoint",
            }
            if captured_notes:
                metadata["agent_notes"] = captured_notes

            individual_id = self.db.insert_individual(
                run_id=self.run_id,
                island_id=island_id,
                generation=generation,
                status="accepted",
                parent_id=parent_id,
                secondary_parent_id=None,
                backend="recovered",
                source_code=candidate_source,
                source_hash=candidate_hash,
                cycles=eval_result.cycles,
                correctness_ok=True,
                metadata=metadata,
            )
            self.db.insert_evaluation(
                run_id=self.run_id,
                individual_id=individual_id,
                correct=True,
                cycles=eval_result.cycles,
                raw=eval_result.raw,
            )

            # Lineage + population updates
            delta = float(eval_result.cycles) - float(parent_cycles) if parent_cycles else None
            self.db.add_lineage_edge(self.run_id, parent_id, individual_id, delta)
            self.db.update_population_after_accept(
                run_id=self.run_id,
                island_id=island_id,
                individual_id=individual_id,
                cycles=float(eval_result.cycles),
                individuals_per_generation=self.config.individuals_per_generation,
            )
            self.db.update_run_best(self.run_id, individual_id, float(eval_result.cycles))

            # Mark the original task as completed so it won't be requeued on resume.
            if task_row is not None:
                self.db.complete_task(task_id)

            recovered.append({
                "individual_id": individual_id,
                "task_id": task_id,
                "island_id": island_id,
                "parent_id": parent_id,
                "cycles": eval_result.cycles,
                "parent_cycles": parent_cycles,
                "recovered_from": recovered_from,
            })
            logger.info(
                "recover.accepted task_id=%s individual_id=%s island=%s cycles=%s parent_cycles=%s from=%s",
                task_id, individual_id, island_id, eval_result.cycles, parent_cycles, recovered_from,
            )

        return recovered

    def recheck_rejected_individuals(
        self,
        *,
        error_filter: str | None = "memory mismatch",
    ) -> list[dict]:
        """Re-evaluate previously rejected individuals and recover those that now pass."""
        target_rel = self.config.target_filename
        target_path = self.paths.template_repo / target_rel
        self._sync_evaluate_script_into_worktree(self.paths.template_repo)
        if not target_path.exists():
            logger.warning("recheck.target_missing run_id=%s target=%s", self.run_id, target_rel)
            return []

        rejected = self.db.list_rejected_individuals(
            self.run_id,
            error_prefix=error_filter,
        )
        if error_filter:
            logger.info(
                "recheck.start run_id=%s error=%s candidates=%s",
                self.run_id,
                error_filter,
                len(rejected),
            )
        else:
            logger.info("recheck.start run_id=%s candidates=%s", self.run_id, len(rejected))

        recovered: list[dict] = []
        for row in rejected:
            old_individual_id = int(row["id"])
            island_id = row.get("island_id")
            parent_id = row.get("parent_id")
            source_code = str(row.get("source_code") or "")
            if island_id is None or parent_id is None or not source_code.strip():
                continue
            parent_id = int(parent_id)

            candidate_hash = source_hash(source_code)
            if self.db.source_hash_exists_accepted(self.run_id, candidate_hash):
                logger.info(
                    "recheck.skip task_id=%s reason=duplicate_accepted_hash",
                    old_individual_id,
                )
                continue

            try:
                parent = self.db.get_individual(parent_id)
            except KeyError:
                logger.info(
                    "recheck.skip task_id=%s reason=missing_parent parent_id=%s",
                    old_individual_id,
                    parent_id,
                )
                continue

            try:
                pop = self.db.get_population(self.run_id, int(island_id))
            except KeyError:
                logger.info(
                    "recheck.skip task_id=%s reason=missing_population island=%s",
                    old_individual_id,
                    island_id,
                )
                continue

            target_path.write_text(source_code)
            self._sync_evaluate_script_into_worktree(self.paths.template_repo)
            eval_result = self.evaluator.evaluate(self.paths.template_repo)
            if not eval_result.ok or eval_result.cycles is None:
                logger.info(
                    "recheck.eval_failed old_id=%s ok=%s cycles=%s error=%s",
                    old_individual_id,
                    eval_result.ok,
                    eval_result.cycles,
                    eval_result.error,
                )
                continue

            parent_cycles = parent.get("cycles")
            parent_metadata = parent.get("metadata_json", {})
            inherited_notes = (
                parent_metadata.get("agent_notes")
                if isinstance(parent_metadata, dict)
                else None
            )
            metadata = {
                "recovered_from_rejected_id": old_individual_id,
                "recovery_error": (row.get("raw_json") or {}).get("errors", [""])[0]
                if (row.get("raw_json") or {}).get("errors")
                else "",
                "recovery_method": "recheck_rejected",
            }
            if isinstance(inherited_notes, dict) and inherited_notes:
                metadata["agent_notes"] = inherited_notes
            individual_id = self.db.insert_individual(
                run_id=self.run_id,
                island_id=int(island_id),
                generation=int(pop["generation"]),
                status="accepted",
                parent_id=parent_id,
                secondary_parent_id=None,
                backend="recovered_recheck",
                source_code=source_code,
                source_hash=candidate_hash,
                cycles=eval_result.cycles,
                correctness_ok=True,
                metadata=metadata,
            )
            self.db.insert_evaluation(
                run_id=self.run_id,
                individual_id=individual_id,
                correct=True,
                cycles=eval_result.cycles,
                raw=eval_result.raw,
            )
            delta = (
                float(eval_result.cycles) - float(parent_cycles)
                if parent_cycles is not None
                else None
            )
            self.db.add_lineage_edge(self.run_id, parent_id, individual_id, delta)
            pop_update = self.db.update_population_after_accept(
                run_id=self.run_id,
                island_id=int(island_id),
                individual_id=individual_id,
                cycles=float(eval_result.cycles),
                individuals_per_generation=self.config.individuals_per_generation,
            )
            self.db.update_run_best(self.run_id, individual_id, float(eval_result.cycles))
            recovered.append(
                {
                    "individual_id": individual_id,
                    "old_individual_id": old_individual_id,
                    "recovered_from": f"rejected:{old_individual_id}",
                    "island_id": int(island_id),
                    "parent_id": parent_id,
                    "cycles": eval_result.cycles,
                    "parent_cycles": parent_cycles,
                    "generation": int(pop["generation"]),
                    "accepted_generation": pop_update.get("generation"),
                }
            )
            logger.info(
                "recheck.accepted old_id=%s individual_id=%s island=%s cycles=%s",
                old_individual_id,
                individual_id,
                island_id,
                eval_result.cycles,
            )

        return recovered

    def _write_state_file(self) -> None:
        run = self.db.get_run(self.run_id)
        populations = self.db.list_populations(self.run_id)
        state = {
            "run_id": self.run_id,
            "timestamp": now_iso(),
            "status": run["status"],
            "best_cycles": run["best_cycles"],
            "best_individual_id": run["best_individual_id"],
            "window_index": run["window_index"],
            "window_size": run["window_size"],
            "accepted_count": self.db.accepted_count(self.run_id),
            "pending_or_running_tasks": self.db.pending_or_running_count(self.run_id),
            "populations": populations,
        }
        self.paths.state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def _status_hint(
    cycles: float | None, best_cycles: float | None, *, correctness: bool
) -> str:
    if not correctness:
        return "correctness_fail"
    if cycles is None or best_cycles is None:
        return "unknown"
    return "improved" if float(cycles) <= float(best_cycles) else "regressed"


def _build_delta_vs_best(cycles: float | None, best_cycles: float | None) -> str:
    if cycles is None or best_cycles is None:
        return "unknown"
    delta = float(cycles) - float(best_cycles)
    sign = "+" if delta >= 0 else "-"
    return f"{sign}{abs(delta):.1f} cycles (best={float(best_cycles):.1f})"


def _coerce_cycles(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _select_optimize_context_limits(
    *,
    db: EvolutionDB,
    config: HarnessConfig,
    parent: dict[str, Any],
    parent_cycles: float | None,
) -> OptimizeContextLimits:
    full_recent_titles_limit = max(1, int(config.recent_optimize_titles_limit))

    small_recent_titles_limit = min(
        full_recent_titles_limit,
        max(
            1,
            int(
                getattr(
                    config,
                    "optimize_context_small_recent_optimize_titles_limit",
                    full_recent_titles_limit,
                )
            ),
        ),
    )
    threshold = max(0.0, float(getattr(config, "optimize_context_large_delta_cycles", 150.0)))

    def _small(profile: str, delta_cycles: float | None = None) -> OptimizeContextLimits:
        return OptimizeContextLimits(
            recent_titles_limit=small_recent_titles_limit,
            profile=profile,
            delta_cycles=delta_cycles,
        )

    parent_parent_id = parent.get("parent_id")
    if parent_parent_id is None:
        return _small("small_seed_parent")

    try:
        grandparent = db.get_individual(int(parent_parent_id))
    except Exception:
        return _small("small_missing_parent")

    grandparent_cycles = _coerce_cycles(grandparent.get("cycles"))
    if parent_cycles is None or grandparent_cycles is None:
        return _small("small_missing_delta")

    delta_cycles = abs(float(parent_cycles) - float(grandparent_cycles))
    if delta_cycles >= threshold:
        return OptimizeContextLimits(
            recent_titles_limit=full_recent_titles_limit,
            profile="full_large_delta",
            delta_cycles=delta_cycles,
        )
    return _small("small_low_delta", delta_cycles)


def _format_cycles(cycles: float | None) -> str:
    if cycles is None:
        return "unknown"
    return f"{float(cycles):.1f}"


def _format_pct(parent_cycles: float | None, child_cycles: float | None) -> str:
    improvement = _compute_pct(parent_cycles, child_cycles)
    if improvement is None:
        return "unknown"
    return f"{improvement:+.2f}%"


def _compute_pct(parent_cycles: float | None, child_cycles: float | None) -> float | None:
    if parent_cycles is None or child_cycles is None or parent_cycles <= 0:
        return None
    return ((parent_cycles - child_cycles) / parent_cycles) * 100.0


def _parse_optimize_output_contract(text: str) -> dict[str, str]:
    if not text:
        return {"title": "", "insights": ""}

    def _extract_tag(tag_name: str) -> str:
        pattern = re.compile(
            rf"<{tag_name}>\s*(.*?)\s*</{tag_name}>",
            flags=re.DOTALL | re.IGNORECASE,
        )
        matches = [m.strip() for m in pattern.findall(text) if m and m.strip()]
        if not matches:
            return ""
        return max(matches, key=len).strip()

    title_raw = _extract_tag("TITLE")
    insights_raw = _extract_tag("insights")
    title = re.sub(r"\s+", " ", title_raw).strip()[:220]
    insights = insights_raw.strip()[:4000]
    return {"title": title, "insights": insights}


def _recover_candidate_source_from_session(
    *,
    worktree_path: Path,
    target_rel: str,
    template_text: str,
    parent_text: str,
    materialize_source: Any,
) -> tuple[str | None, str | None]:
    candidates = [
        (target_rel, worktree_path / target_rel),
        ("checkpoint.py", worktree_path / "checkpoint.py"),
    ]
    for label, path in candidates:
        if not path.exists() or not path.is_file():
            continue
        try:
            raw_text = path.read_text()
        except Exception:
            continue
        if not raw_text.strip():
            continue
        try:
            materialized = materialize_source(raw_text, template_text)
        except Exception:
            continue
        if materialized == parent_text:
            continue
        return materialized, label
    return None, None


def _optimize_output_metadata_patch(parsed: dict[str, str]) -> dict[str, Any]:
    title = str(parsed.get("title", "")).strip()
    insights = str(parsed.get("insights", "")).strip()
    out: dict[str, Any] = {}
    if title:
        out["optimize_title"] = title[:220]
    if insights:
        out["optimize_insights"] = insights[:4000]
    return out


def _extract_optimize_title_from_metadata(metadata: Any) -> str:
    if not isinstance(metadata, dict):
        return ""
    title = str(metadata.get("optimize_title", "")).strip()
    if title:
        return title[:220]
    legacy = metadata.get("optimize_output")
    if isinstance(legacy, dict):
        return str(legacy.get("title", "")).strip()[:220]
    return ""


def _normalize_optimize_title(title: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", " ", str(title).lower())
    return re.sub(r"\s+", " ", normalized).strip()


def _find_title_novelty_conflict(
    candidate_title: str,
    *,
    parent_title: str,
    recent_titles: list[dict[str, Any]],
) -> tuple[str, str] | None:
    candidate_norm = _normalize_optimize_title(candidate_title)
    if not candidate_norm:
        return None
    parent_norm = _normalize_optimize_title(parent_title)
    if parent_norm and candidate_norm == parent_norm:
        return ("parent", parent_title)
    for item in recent_titles:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        if not title:
            continue
        if _normalize_optimize_title(title) == candidate_norm:
            return ("recent_title", title)
    return None


def _extract_candidate_idea(text: str) -> str:
    if not text:
        return ""
    parsed = _parse_optimize_output_contract(text)
    title = parsed.get("title", "")
    if title:
        return title[:220]
    content = text
    fenced = re.search(r"```(?:markdown|md)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if fenced:
        content = fenced.group(1)
    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("```"):
            continue
        line = re.sub(r"^[-*]\s*", "", line).strip()
        if not line:
            continue
        if ":" in line:
            label, rest = line.split(":", 1)
            if label.strip().lower() in {"idea", "hypothesis", "plan", "approach", "change"}:
                line = rest.strip()
        if line and not line.startswith("```"):
            return line[:220]
    return ""


_AGENT_NOTES_MAX_BYTES = 32_768
_AGENT_NOTES_PER_FILE_MAX = 16_384
_AGENT_NOTES_FILES = ("progress.md",)

_ANALYSIS_SCRIPTS_MAX_BYTES = 65_536
_ANALYSIS_SCRIPTS_PER_FILE_MAX = 16_384


def _capture_agent_notes(worktree_path: Path) -> dict[str, str] | None:
    """Read agent notes from the worktree's notes/ directory."""
    notes_dir = worktree_path / "notes"
    if not notes_dir.is_dir():
        return None
    captured: dict[str, str] = {}
    total = 0
    for fname in _AGENT_NOTES_FILES:
        fpath = notes_dir / fname
        if not fpath.is_file():
            continue
        try:
            content = fpath.read_text(errors="replace")
        except OSError:
            continue
        content = content.rstrip()
        if not content:
            continue
        if len(content.encode("utf-8", errors="replace")) > _AGENT_NOTES_PER_FILE_MAX:
            content = content[:_AGENT_NOTES_PER_FILE_MAX]
        encoded_len = len(content.encode("utf-8", errors="replace"))
        if total + encoded_len > _AGENT_NOTES_MAX_BYTES:
            remaining = _AGENT_NOTES_MAX_BYTES - total
            if remaining <= 0:
                break
            content = content[:remaining]
        captured[fname] = content
        total += len(content.encode("utf-8", errors="replace"))
    return captured if captured else None


def _inject_parent_notes(worktree_path: Path, agent_notes: dict[str, str]) -> None:
    """Write inherited parent notes into notes/parent_session.md (not captured, breaks chain)."""
    notes_dir = worktree_path / "notes"
    try:
        notes_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("mutate.inject_parent_notes mkdir failed: %s", exc)
        return
    parts = []
    for fname in _AGENT_NOTES_FILES:
        content = agent_notes.get(fname)
        if content:
            parts.append(str(content))
    if not parts:
        return
    combined = "\n\n".join(parts)
    try:
        (notes_dir / "parent_session.md").write_text(combined)
    except OSError as exc:
        logger.warning("mutate.inject_parent_notes write parent_session.md failed: %s", exc)


_PRIOR_ATTEMPTS_MAX_BYTES = 32_768

# Sentinel phrases that appear in the unfilled progress template.
# If ALL of these are present, the agent never did real work.
_UNFILLED_TEMPLATE_SENTINELS = (
    "baseline_cycles: unknown",
    "best_cycles: unknown",
    "active_direction: unknown",
    "eval_count: N / probe_budget",
)


def _is_unfilled_progress_template(content: str) -> bool:
    """Return True if *content* is the stock progress template with no real edits."""
    return all(s in content for s in _UNFILLED_TEMPLATE_SENTINELS)


def _inject_prior_attempts(
    worktree_path: Path, attempts: list[dict[str, Any]]
) -> None:
    """Write notes/prior_attempts.md summarising previous failed attempts on this parent."""
    if not attempts:
        return
    notes_dir = worktree_path / "notes"
    try:
        notes_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("mutate.inject_prior_attempts mkdir failed: %s", exc)
        return

    parts: list[str] = [
        "# Prior Attempts on This Parent",
        "",
        "Other agents already tried to optimize this same parent. Their notes are below.",
        "- **accepted**: the attempt produced a valid improvement.",
        "- **rejected**: the attempt failed (incorrect, duplicate, or no improvement).",
        "Learn from both: build on what worked, avoid repeating what didn't.",
        "",
    ]
    total = sum(len(line.encode("utf-8", errors="replace")) for line in parts)

    for attempt in attempts:
        meta = attempt.get("metadata_json", {})
        if not isinstance(meta, dict):
            continue
        agent_notes = meta.get("agent_notes")
        if not isinstance(agent_notes, dict):
            continue
        progress_content = agent_notes.get("progress.md", "")
        if not progress_content:
            continue
        # Skip entries that are just the unfilled template (no real work done)
        if _is_unfilled_progress_template(progress_content):
            continue

        optimize_title = meta.get("optimize_title", "")
        reason = meta.get("reason", "")
        header = f"## Attempt {attempt['id']} — {attempt['status']}"
        if attempt.get("cycles") is not None:
            header += f" ({attempt['cycles']} cycles)"
        if reason:
            header += f" [{reason}]"
        if optimize_title:
            header += f" — {optimize_title}"
        section = f"{header}\n\n{progress_content}\n"

        section_bytes = len(section.encode("utf-8", errors="replace"))
        if total + section_bytes > _PRIOR_ATTEMPTS_MAX_BYTES:
            remaining = _PRIOR_ATTEMPTS_MAX_BYTES - total
            if remaining <= 0:
                break
            section = section[:remaining]
        parts.append(section)
        total += len(section.encode("utf-8", errors="replace"))

    if len(parts) <= 7:
        # Only preamble, no actual attempt data
        return

    try:
        (notes_dir / "prior_attempts.md").write_text("\n".join(parts))
    except OSError as exc:
        logger.warning(
            "mutate.inject_prior_attempts write prior_attempts.md failed: %s", exc
        )


def _capture_analysis_scripts(worktree_path: Path) -> dict[str, str] | None:
    """Read analysis scripts from the worktree's analysis_scripts/ directory."""
    scripts_dir = worktree_path / "analysis_scripts"
    if not scripts_dir.is_dir():
        return None
    captured: dict[str, str] = {}
    total = 0
    for fpath in sorted(scripts_dir.iterdir()):
        if not fpath.is_file() or fpath.name.startswith("."):
            continue
        try:
            content = fpath.read_text(errors="replace")
        except OSError:
            continue
        content = content.rstrip()
        if not content:
            continue
        if len(content.encode("utf-8", errors="replace")) > _ANALYSIS_SCRIPTS_PER_FILE_MAX:
            content = content[:_ANALYSIS_SCRIPTS_PER_FILE_MAX]
        encoded_len = len(content.encode("utf-8", errors="replace"))
        if total + encoded_len > _ANALYSIS_SCRIPTS_MAX_BYTES:
            remaining = _ANALYSIS_SCRIPTS_MAX_BYTES - total
            if remaining <= 0:
                break
            content = content[:remaining]
        captured[fpath.name] = content
        total += len(content.encode("utf-8", errors="replace"))
    return captured if captured else None


def _inject_parent_analysis_scripts(
    worktree_path: Path, scripts: dict[str, str]
) -> None:
    """Write inherited parent analysis scripts into the worktree."""
    scripts_dir = worktree_path / "analysis_scripts"
    try:
        scripts_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("mutate.inject_parent_analysis_scripts mkdir failed: %s", exc)
        return
    for fname, content in scripts.items():
        if not content:
            continue
        try:
            (scripts_dir / fname).write_text(str(content))
        except OSError as exc:
            logger.warning(
                "mutate.inject_parent_analysis_scripts write %s failed: %s", fname, exc
            )


_NOTES_TEMPLATE_DIR = Path(__file__).resolve().parent / "prompts"
_NOTES_TEMPLATES = {
    "progress.md": "notes_progress_template.md",
}


def _write_note_templates(
    worktree_path: Path,
    *,
    run_id: str,
    island_id: int,
    parent_id: int,
) -> None:
    """Write fresh note templates into the worktree's notes/ directory."""
    notes_dir = worktree_path / "notes"
    try:
        notes_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("mutate.write_note_templates mkdir failed: %s", exc)
        return
    subs = {
        "{{RUN_ID}}": str(run_id),
        "{{ISLAND_ID}}": str(island_id),
        "{{PARENT_ID}}": str(parent_id),
    }
    for dest_name, template_name in _NOTES_TEMPLATES.items():
        template_path = _NOTES_TEMPLATE_DIR / template_name
        try:
            content = template_path.read_text()
        except OSError as exc:
            logger.warning(
                "mutate.write_note_templates read %s failed: %s",
                template_name,
                exc,
            )
            continue
        for placeholder, value in subs.items():
            content = content.replace(placeholder, value)
        try:
            (notes_dir / dest_name).write_text(content)
        except OSError as exc:
            logger.warning(
                "mutate.write_note_templates write %s failed: %s",
                dest_name,
                exc,
            )


def _task_brief(task: TaskRecord) -> str:
    payload = task.payload if isinstance(task.payload, dict) else {}
    if task.type == TaskType.OPTIMIZE:
        return f"task={task.id} parent={payload.get('parent_id', '?')}"
    if task.type == TaskType.MIGRATE:
        return f"task={task.id} generation={payload.get('generation', '?')}"
    return f"task={task.id}"


def _build_performance_string(rec: dict[str, Any], correctness: bool) -> str:
    cycles = rec.get("cycles")
    if cycles is None:
        cycles_s = "unknown"
    else:
        cycles_s = f"{float(cycles):.1f}"
    return (
        f"cycles={cycles_s}; correctness={'pass' if correctness else 'fail'}; "
        f"island={rec.get('island_id')}; generation={rec.get('generation')}; parent_id={rec.get('parent_id')}"
    )


def _format_errors(eval_row: dict[str, Any] | None) -> str:
    if not eval_row:
        return "unknown"
    raw = eval_row.get("raw_json", {})
    errors = raw.get("errors", [])
    if not isinstance(errors, list):
        return str(errors)
    if not errors:
        return "none"
    return "; ".join(str(e) for e in errors[:6])


def run_new(repo_root: Path, runs_root: Path, config: HarnessConfig, run_id: str | None, step: bool = False) -> str:
    resolved_run_id = run_id or default_run_id()
    harness = EvolutionHarness(
        repo_root=repo_root,
        runs_root=runs_root,
        run_id=resolved_run_id,
        config=config,
        resume=False,
    )
    if step:
        harness._step_requested = True
    harness.run()
    return resolved_run_id


def run_resume(
    repo_root: Path,
    runs_root: Path,
    run_id: str,
    config_override: HarnessConfig | None = None,
    recover: bool = False,
    step: bool = False,
) -> list[dict]:
    """Resume an existing run. Returns list of recovered individuals (empty if recover=False)."""
    cfg = config_override or HarnessConfig()
    harness = EvolutionHarness(
        repo_root=repo_root,
        runs_root=runs_root,
        run_id=run_id,
        config=cfg,
        resume=True,
    )
    if step:
        harness._step_requested = True
    return harness.run(recover=recover)


def run_recover(repo_root: Path, runs_root: Path, run_id: str) -> list[dict]:
    harness = EvolutionHarness(
        repo_root=repo_root,
        runs_root=runs_root,
        run_id=run_id,
        config=HarnessConfig(),
        resume=True,
    )
    harness.initialize()
    return harness.recover_worktree_checkpoints()


def run_recheck_rejected(
    repo_root: Path,
    runs_root: Path,
    run_id: str,
    *,
    error_filter: str | None = "memory mismatch",
) -> list[dict]:
    harness = EvolutionHarness(
        repo_root=repo_root,
        runs_root=runs_root,
        run_id=run_id,
        config=HarnessConfig(),
        resume=True,
    )
    harness.initialize()
    return harness.recheck_rejected_individuals(error_filter=error_filter)
