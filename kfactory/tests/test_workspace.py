from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kfactory.workspace import WorkspaceManager


class WorkspaceManagerTests(unittest.TestCase):
    def test_create_worktree_reuses_existing_session_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs_root = root / "runs"
            source_dir = root / "source"
            source_dir.mkdir(parents=True, exist_ok=True)
            (source_dir / "perf_takehome.py").write_text("def f():\n    return 1\n")

            evaluate_script = root / "evaluate.py"
            evaluate_script.write_text("print('ok')\n")

            manager = WorkspaceManager(repo_root=root, runs_root=runs_root)
            paths = manager.create_run_paths("run_test")
            manager.bootstrap_template_repo(paths, source_dir, evaluate_script)

            first_worktree, first_branch = manager.create_worktree(paths, task_id=7)
            self.assertTrue(first_worktree.exists())
            self.assertEqual(first_branch, "session_7")

            # Simulate a previous attempt that left the branch behind.
            manager.remove_worktree(paths, first_worktree)
            self.assertFalse(first_worktree.exists())

            second_worktree, second_branch = manager.create_worktree(paths, task_id=7)
            self.assertEqual(second_branch, "session_7")
            self.assertTrue(second_worktree.exists())


if __name__ == "__main__":
    unittest.main()
