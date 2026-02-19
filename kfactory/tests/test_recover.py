from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from kfactory.config import HarnessConfig
from kfactory.models import EvaluationResult, TaskType
from kfactory.runner import EvolutionHarness
from kfactory.target import source_hash


def _make_source(body: str) -> str:
    """Create a minimal full-source string that passes _looks_like_full_source."""
    return (
        'from problem import Problem\n'
        'class KernelBuilder:\n'
        f'    {body}\n'
        'if __name__ == "__main__":\n'
        '    pass\n'
    )


BASELINE_SOURCE = _make_source("x = 1")
CHECKPOINT_SOURCE = _make_source("x = 2  # improved")


class RecoverWorktreeCheckpointsTests(unittest.TestCase):
    def _make_harness(self, tmpdir: Path) -> EvolutionHarness:
        repo_root = tmpdir / "repo"
        repo_root.mkdir()
        runs_root = tmpdir / "runs"
        runs_root.mkdir()

        config = HarnessConfig()
        run_id = "test_recover_run"

        harness = EvolutionHarness(
            repo_root=repo_root,
            runs_root=runs_root,
            run_id=run_id,
            config=config,
            resume=False,
        )
        return harness

    def _setup_run(self, harness: EvolutionHarness) -> int:
        """Create a run with a seed individual. Returns the seed individual_id."""
        from kfactory.utils import utc_ts

        harness.db.create_run(
            run_id=harness.run_id,
            config=harness.config.to_mapping(),
            run_dir=str(harness.paths.run_dir),
            template_repo=str(harness.paths.template_repo),
            baseline_commit="abc123",
            cycle_seed=42,
            window_size=5,
        )
        harness.db.init_populations(harness.run_id, 1)

        individual_id = harness.db.insert_individual(
            run_id=harness.run_id,
            island_id=0,
            generation=0,
            status="accepted",
            parent_id=None,
            secondary_parent_id=None,
            backend="baseline",
            source_code=BASELINE_SOURCE,
            source_hash=source_hash(BASELINE_SOURCE),
            cycles=1000.0,
            correctness_ok=True,
            metadata={"seeded": True},
        )
        harness.db.seed_population_best(
            run_id=harness.run_id,
            island_id=0,
            individual_id=individual_id,
            cycles=1000.0,
        )
        harness.db.update_run_best(harness.run_id, individual_id, 1000.0)
        return individual_id

    def _create_task(self, harness: EvolutionHarness, parent_id: int) -> int:
        """Create a failed optimize task. Returns task_id."""
        task_id = harness.db.enqueue_task(
            run_id=harness.run_id,
            task_type=TaskType.OPTIMIZE,
            island_id=0,
            payload={"parent_id": parent_id, "island_id": 0},
        )
        # Mark the task as failed (not succeeded) so recovery picks it up
        harness.db.fail_task(task_id, error="timed out")
        return task_id

    def _create_worktree(
        self, harness: EvolutionHarness, task_id: int, *, checkpoint: str | None = None, target: str | None = None
    ) -> Path:
        """Create a fake worktree directory with optional checkpoint/target files."""
        worktree_dir = harness.paths.worktrees_dir / f"session_{task_id}"
        worktree_dir.mkdir(parents=True, exist_ok=True)
        if checkpoint is not None:
            (worktree_dir / "checkpoint.py").write_text(checkpoint)
        if target is not None:
            (worktree_dir / harness.config.target_filename).write_text(target)
        return worktree_dir

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_recovers_checkpoint(self, _mock_backends: MagicMock) -> None:
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)

            # Set up template repo with baseline source
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)

            parent_id = self._setup_run(harness)
            task_id = self._create_task(harness, parent_id)
            self._create_worktree(harness, task_id, checkpoint=CHECKPOINT_SOURCE)

            eval_result = EvaluationResult(ok=True, cycles=900.0, raw={"test": True})
            with patch.object(harness.evaluator, "evaluate", return_value=eval_result):
                recovered = harness.recover_worktree_checkpoints()

            self.assertEqual(len(recovered), 1)
            r = recovered[0]
            self.assertEqual(r["task_id"], task_id)
            self.assertEqual(r["island_id"], 0)
            self.assertEqual(r["parent_id"], parent_id)
            self.assertEqual(r["cycles"], 900.0)
            self.assertEqual(r["parent_cycles"], 1000.0)
            self.assertEqual(r["recovered_from"], "checkpoint.py")

            # Verify individual was inserted into DB
            ind = harness.db.get_individual(r["individual_id"])
            self.assertEqual(ind["status"], "accepted")
            self.assertEqual(ind["backend"], "recovered")
            self.assertEqual(ind["cycles"], 900.0)
            self.assertEqual(ind["source_code"], CHECKPOINT_SOURCE)

            # Verify the original task was marked as completed
            task_row = harness.db.get_task(task_id)
            self.assertEqual(task_row["status"], "succeeded")

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_skips_succeeded_task(self, _mock_backends: MagicMock) -> None:
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)

            parent_id = self._setup_run(harness)
            task_id = harness.db.enqueue_task(
                run_id=harness.run_id,
                task_type=TaskType.OPTIMIZE,
                island_id=0,
                payload={"parent_id": parent_id, "island_id": 0},
            )
            # Mark as succeeded - recovery should skip
            harness.db.complete_task(task_id)
            self._create_worktree(harness, task_id, checkpoint=CHECKPOINT_SOURCE)

            recovered = harness.recover_worktree_checkpoints()
            self.assertEqual(len(recovered), 0)

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_skips_duplicate_hash(self, _mock_backends: MagicMock) -> None:
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)

            parent_id = self._setup_run(harness)

            # Insert an individual with the same source hash
            harness.db.insert_individual(
                run_id=harness.run_id,
                island_id=0,
                generation=0,
                status="accepted",
                parent_id=parent_id,
                secondary_parent_id=None,
                backend="claude",
                source_code=CHECKPOINT_SOURCE,
                source_hash=source_hash(CHECKPOINT_SOURCE),
                cycles=950.0,
                correctness_ok=True,
            )

            task_id = self._create_task(harness, parent_id)
            self._create_worktree(harness, task_id, checkpoint=CHECKPOINT_SOURCE)

            recovered = harness.recover_worktree_checkpoints()
            self.assertEqual(len(recovered), 0)

            # Task should still be marked completed even though no new individual was inserted
            task_row = harness.db.get_task(task_id)
            self.assertEqual(task_row["status"], "succeeded")

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_skips_failed_eval(self, _mock_backends: MagicMock) -> None:
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)

            parent_id = self._setup_run(harness)
            task_id = self._create_task(harness, parent_id)
            self._create_worktree(harness, task_id, checkpoint=CHECKPOINT_SOURCE)

            eval_result = EvaluationResult(ok=False, error="correctness failed")
            with patch.object(harness.evaluator, "evaluate", return_value=eval_result):
                recovered = harness.recover_worktree_checkpoints()

            self.assertEqual(len(recovered), 0)

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_prefers_checkpoint_over_target(self, _mock_backends: MagicMock) -> None:
        """checkpoint.py should be preferred over perf_takehome.py."""
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)

            parent_id = self._setup_run(harness)
            task_id = self._create_task(harness, parent_id)

            target_source = _make_source("x = 3  # target version")
            self._create_worktree(
                harness, task_id, checkpoint=CHECKPOINT_SOURCE, target=target_source
            )

            eval_result = EvaluationResult(ok=True, cycles=900.0, raw={"test": True})
            with patch.object(harness.evaluator, "evaluate", return_value=eval_result):
                recovered = harness.recover_worktree_checkpoints()

            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0]["recovered_from"], "checkpoint.py")

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_falls_back_to_target_when_no_checkpoint(self, _mock_backends: MagicMock) -> None:
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)

            parent_id = self._setup_run(harness)
            task_id = self._create_task(harness, parent_id)
            self._create_worktree(harness, task_id, target=CHECKPOINT_SOURCE)

            eval_result = EvaluationResult(ok=True, cycles=900.0, raw={"test": True})
            with patch.object(harness.evaluator, "evaluate", return_value=eval_result):
                recovered = harness.recover_worktree_checkpoints()

            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0]["recovered_from"], harness.config.target_filename)

    @patch.object(EvolutionHarness, "_init_backends", return_value={})
    def test_no_worktrees_dir(self, _mock_backends: MagicMock) -> None:
        with TemporaryDirectory() as td:
            tmpdir = Path(td)
            harness = self._make_harness(tmpdir)
            harness.paths.template_repo.mkdir(parents=True, exist_ok=True)
            (harness.paths.template_repo / harness.config.target_filename).write_text(BASELINE_SOURCE)
            self._setup_run(harness)

            # Remove worktrees dir if it was created
            import shutil
            if harness.paths.worktrees_dir.exists():
                shutil.rmtree(harness.paths.worktrees_dir)

            recovered = harness.recover_worktree_checkpoints()
            self.assertEqual(len(recovered), 0)


class CLIRecoverTests(unittest.TestCase):
    def test_recover_subcommand_parsed(self) -> None:
        from kfactory.cli import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["recover", "--run-id", "test_run"])
        self.assertEqual(args.command, "recover")
        self.assertEqual(args.run_id, "test_run")

    def test_recover_latest_parsed(self) -> None:
        from kfactory.cli import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["recover", "--latest"])
        self.assertEqual(args.command, "recover")
        self.assertTrue(args.latest)

    def test_resume_recover_flag_parsed(self) -> None:
        from kfactory.cli import _build_parser

        parser = _build_parser()
        args = parser.parse_args(["resume", "--latest", "--recover"])
        self.assertEqual(args.command, "resume")
        self.assertTrue(args.recover)
        self.assertTrue(args.latest)


if __name__ == "__main__":
    unittest.main()
