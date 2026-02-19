from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .utils import ensure_dir


@dataclass
class RunPaths:
    run_dir: Path
    db_path: Path
    template_repo: Path
    worktrees_dir: Path
    logs_dir: Path
    config_path: Path
    state_path: Path


class WorkspaceManager:
    def __init__(self, repo_root: Path, runs_root: Path, source_dir: Path | None = None):
        self.repo_root = repo_root
        self.runs_root = runs_root
        self.source_dir = source_dir
        ensure_dir(runs_root)

    def create_run_paths(self, run_id: str) -> RunPaths:
        run_dir = ensure_dir(self.runs_root / run_id)
        return RunPaths(
            run_dir=run_dir,
            db_path=run_dir / "evolution.sqlite",
            template_repo=ensure_dir(run_dir / "template_repo"),
            worktrees_dir=ensure_dir(run_dir / "worktrees"),
            logs_dir=ensure_dir(run_dir / "logs"),
            config_path=run_dir / "run_config.yaml",
            state_path=run_dir / "run_state.json",
        )

    def latest_run_id(self) -> str | None:
        candidates = [p for p in self.runs_root.iterdir() if p.is_dir()]
        if not candidates:
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0].name

    def bootstrap_template_repo(
        self,
        paths: RunPaths,
        source_takehome_dir: Path,
        evaluate_script_src: Path,
    ) -> str:
        if (paths.template_repo / ".git").exists():
            return self._head_commit(paths.template_repo)

        self._copy_source_tree(source_takehome_dir, paths.template_repo)
        shutil.copy2(evaluate_script_src, paths.template_repo / "evaluate.py")

        self._run_git(paths.template_repo, ["init"])
        self._run_git(paths.template_repo, ["config", "user.email", "evo-harness@local"])
        self._run_git(paths.template_repo, ["config", "user.name", "kfactory"])
        self._run_git(paths.template_repo, ["add", "."])
        self._run_git(paths.template_repo, ["commit", "-m", "baseline"])
        self._run_git(paths.template_repo, ["branch", "-M", "main"])
        return self._head_commit(paths.template_repo)

    def create_worktree(self, paths: RunPaths, task_id: int) -> tuple[Path, str]:
        branch = f"session_{task_id}"
        worktree_path = paths.worktrees_dir / branch
        # Resume/retry can leave stale worktree metadata behind after interruption.
        self._run_git(paths.template_repo, ["worktree", "prune"])
        if worktree_path.exists():
            self.remove_worktree(paths, worktree_path)
        self._run_git(
            paths.template_repo,
            ["worktree", "add", "-B", branch, str(worktree_path), "main"],
        )
        self._sync_auxiliary_dirs(worktree_path)
        return worktree_path, branch

    _AUXILIARY_DIRS = ("analysis_scripts",)

    def _sync_auxiliary_dirs(self, worktree_path: Path) -> None:
        """Copy auxiliary directories from the source tree into the worktree."""
        if self.source_dir is None:
            return
        for name in self._AUXILIARY_DIRS:
            src = self.source_dir / name
            dst = worktree_path / name
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)

    def remove_worktree(self, paths: RunPaths, worktree_path: Path) -> None:
        if worktree_path.exists():
            try:
                self._run_git(
                    paths.template_repo,
                    ["worktree", "remove", "-f", str(worktree_path)],
                )
            except Exception:
                shutil.rmtree(worktree_path, ignore_errors=True)
            self._run_git(paths.template_repo, ["worktree", "prune"])

    def _copy_source_tree(self, src: Path, dst: Path) -> None:
        if any(dst.iterdir()):
            raise RuntimeError(f"Template directory is not empty: {dst}")
        for item in src.iterdir():
            if item.name == "__pycache__":
                continue
            if item.is_dir():
                shutil.copytree(item, dst / item.name)
            else:
                shutil.copy2(item, dst / item.name)

    def _run_git(self, cwd: Path, args: list[str]) -> None:
        cmd = ["git", *args]
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"git command failed: {' '.join(cmd)}\nstdout={proc.stdout}\nstderr={proc.stderr}"
            )

    def _head_commit(self, cwd: Path) -> str:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git rev-parse failed: {proc.stderr}")
        return proc.stdout.strip()
