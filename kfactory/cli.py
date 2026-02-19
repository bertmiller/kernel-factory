from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import HarnessConfig
from .logging_utils import configure_logging
from .runner import run_new, run_recover, run_recheck_rejected, run_resume
from .workspace import WorkspaceManager


OPENING_BANNER = r"""
                 _[]_      _[]_      _[]_
                |    |    |    |    |    |
        /\      |____|____|____|____|____|
       /  \     |   _   _   _   _   _    |\
      / /\ \____|  |_| |_| |_| |_| |_|   | \
     /_/  \_____|   _   _   _   _   _    |  \
     |  _   _   _  |_| |_| |_| |_| |_|  _|  |
     | |_| |_| |_| |_| |_| |_| |_| |_| | |  |
     |  _   _   _   _   _   _   _   _  | |  |
     | |_| |_| |_| |_| |_| |_| |_| |_| | |  |
     |_________________________________|_|__|

               K E R N E L   F A C T O R Y
"""


def _print_opening_banner() -> None:
    # Keep machine-consumable command output stable in non-interactive contexts.
    if not sys.stdout.isatty():
        return
    print(OPENING_BANNER)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="kfactory kernel optimization harness")
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Start a new evolutionary run")
    run_cmd.add_argument("--config", required=True, help="Path to run config (JSON/YAML)")
    run_cmd.add_argument("--run-id", default=None, help="Optional explicit run id")
    run_cmd.add_argument(
        "--repo-root",
        default=".",
        help="Repository root (default: current working directory)",
    )
    run_cmd.add_argument(
        "--runs-root",
        default="runs",
        help="Runs directory, relative to repo root unless absolute",
    )
    run_cmd.add_argument(
        "--claude",
        action="store_true",
        help="Use Claude as the sole backend for agent tasks",
    )
    run_cmd.add_argument(
        "--claude-model",
        default=None,
        help="Claude model for Claude backend tasks. Overrides config.",
    )
    run_cmd.add_argument(
        "--claude-reasoning",
        default=None,
        help="Claude reasoning effort/profile override. Passed through to Claude CLI.",
    )
    run_cmd.add_argument("--step", action="store_true", help="Run only 1 generation then pause")
    run_cmd.add_argument(
        "--force-top",
        type=int,
        default=0,
        metavar="N",
        help="Restrict parent selection to the top N candidates by fitness (0 = disabled)",
    )
    run_cmd.add_argument(
        "--max-prior-attempts",
        type=int,
        default=None,
        metavar="N",
        help="Max prior attempts on the same parent to share with new children (default: 10, 0 = disabled)",
    )

    resume_cmd = sub.add_parser("resume", help="Resume an existing run")
    resume_cmd.add_argument("--run-id", default=None, help="Run id to resume")
    resume_cmd.add_argument(
        "--latest",
        action="store_true",
        help="Resume the most recently modified run",
    )
    resume_cmd.add_argument(
        "--repo-root",
        default=".",
        help="Repository root (default: current working directory)",
    )
    resume_cmd.add_argument(
        "--runs-root",
        default="runs",
        help="Runs directory, relative to repo root unless absolute",
    )
    resume_cmd.add_argument(
        "--claude",
        action="store_true",
        help="Use Claude as the sole backend for agent tasks",
    )
    resume_cmd.add_argument(
        "--claude-model",
        default=None,
        help="Claude model for Claude backend tasks. Overrides config.",
    )
    resume_cmd.add_argument(
        "--claude-reasoning",
        default=None,
        help="Claude reasoning effort/profile override. Passed through to Claude CLI.",
    )
    resume_cmd.add_argument(
        "--recover",
        action="store_true",
        help="Recover checkpoints from abandoned worktrees before resuming",
    )
    resume_cmd.add_argument("--step", action="store_true", help="Run only 1 more generation then pause")
    resume_cmd.add_argument(
        "--force-top",
        type=int,
        default=0,
        metavar="N",
        help="Restrict parent selection to the top N candidates by fitness (0 = disabled)",
    )
    resume_cmd.add_argument(
        "--max-prior-attempts",
        type=int,
        default=None,
        metavar="N",
        help="Max prior attempts on the same parent to share with new children (default: 10, 0 = disabled)",
    )

    recover_cmd = sub.add_parser(
        "recover",
        help="Recover checkpoints from abandoned worktrees and inject as individuals",
    )
    recover_cmd.add_argument("--run-id", default=None, help="Run id to recover checkpoints for")
    recover_cmd.add_argument(
        "--latest",
        action="store_true",
        help="Recover from the most recently modified run",
    )
    recheck_cmd = sub.add_parser(
        "recheck-rejected",
        help="Re-evaluate rejected candidates under current evaluator logic",
    )
    recheck_cmd.add_argument("--run-id", default=None, help="Run id to recheck")
    recheck_cmd.add_argument(
        "--latest",
        action="store_true",
        help="Recheck the most recently modified run",
    )
    recheck_cmd.add_argument(
        "--repo-root",
        default=".",
        help="Repository root (default: current working directory)",
    )
    recheck_cmd.add_argument(
        "--runs-root",
        default="runs",
        help="Runs directory, relative to repo root unless absolute",
    )
    recheck_cmd.add_argument(
        "--error-filter",
        default="memory mismatch",
        help="Only recheck rejects whose latest evaluation error contains this string",
    )
    recover_cmd.add_argument(
        "--repo-root",
        default=".",
        help="Repository root (default: current working directory)",
    )
    recover_cmd.add_argument(
        "--runs-root",
        default="runs",
        help="Runs directory, relative to repo root unless absolute",
    )

    dashboard_cmd = sub.add_parser(
        "dashboard",
        help="Launch the local run dashboard web UI",
    )
    dashboard_cmd.add_argument("--run-id", default=None, help="Run id to open by default")
    dashboard_cmd.add_argument(
        "--latest",
        action="store_true",
        help="Prefer most recently modified run when run id is not provided",
    )
    dashboard_cmd.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for dashboard server (default: 127.0.0.1)",
    )
    dashboard_cmd.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Bind port for dashboard server (default: 8765)",
    )
    dashboard_cmd.add_argument(
        "--repo-root",
        default=".",
        help="Repository root (default: current working directory)",
    )
    dashboard_cmd.add_argument(
        "--runs-root",
        default="runs",
        help="Runs directory, relative to repo root unless absolute",
    )

    return parser


def _resolve_run_id(args: argparse.Namespace, repo_root: Path, runs_root: Path) -> str:
    run_id = args.run_id
    if args.latest:
        wm = WorkspaceManager(repo_root, runs_root)
        latest = wm.latest_run_id()
        if latest is None:
            raise SystemExit("No runs found.")
        run_id = latest
    if not run_id:
        raise SystemExit("Provide --run-id or use --latest.")
    return run_id


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    _print_opening_banner()

    configure_logging(level=logging.INFO)

    repo_root = Path(args.repo_root).resolve()
    runs_root = Path(args.runs_root)
    if not runs_root.is_absolute():
        runs_root = repo_root / runs_root
    runs_root = runs_root.resolve()

    if args.command == "run":
        config = HarnessConfig.load(args.config)
        if args.claude:
            config.backend_weights = {"claude": 1.0}
        if args.claude_model:
            config.claude_model = args.claude_model
        if args.claude_reasoning:
            config.claude_reasoning = args.claude_reasoning
        if args.force_top:
            config.force_top_parent = args.force_top
        if args.max_prior_attempts is not None:
            config.max_prior_attempts = args.max_prior_attempts
        run_id = run_new(repo_root, runs_root, config, run_id=args.run_id, step=bool(args.step))
        print(run_id)
        return 0

    if args.command == "resume":
        run_id = _resolve_run_id(args, repo_root, runs_root)
        config_override = None
        if args.claude or args.claude_model or args.claude_reasoning or args.force_top or args.max_prior_attempts is not None:
            config_override = HarnessConfig()
            if args.claude:
                config_override.backend_weights = {"claude": 1.0}
            if args.claude_model:
                config_override.claude_model = args.claude_model
            if args.claude_reasoning:
                config_override.claude_reasoning = args.claude_reasoning
            if args.force_top:
                config_override.force_top_parent = args.force_top
            if args.max_prior_attempts is not None:
                config_override.max_prior_attempts = args.max_prior_attempts
        recovered = run_resume(
            repo_root, runs_root, run_id,
            config_override=config_override,
            recover=bool(args.recover),
            step=bool(args.step),
        )
        if args.recover:
            _print_recover_summary(recovered, run_id)
        return 0

    if args.command == "recover":
        run_id = _resolve_run_id(args, repo_root, runs_root)
        recovered = run_recover(repo_root, runs_root, run_id)
        _print_recover_summary(recovered, run_id)
        return 0
    if args.command == "recheck-rejected":
        run_id = _resolve_run_id(args, repo_root, runs_root)
        recovered = run_recheck_rejected(
            repo_root,
            runs_root,
            run_id,
            error_filter=args.error_filter if args.error_filter else None,
        )
        _print_recover_summary(recovered, run_id)
        return 0

    if args.command == "dashboard":
        from .dashboard import serve_dashboard

        serve_dashboard(
            runs_root=runs_root,
            run_id=args.run_id,
            latest=bool(args.latest),
            host=str(args.host),
            port=int(args.port),
        )
        return 0

    raise SystemExit(f"Unsupported command: {args.command}")


def _print_recover_summary(recovered: list[dict], run_id: str) -> None:
    print(f"Recovery complete for run {run_id}")
    if not recovered:
        print("  No recoverable checkpoints found.")
        return
    print(f"  Recovered {len(recovered)} individual(s):")
    for r in recovered:
        parent_cycles = r.get("parent_cycles")
        parent_str = f"{float(parent_cycles):.1f}" if parent_cycles is not None else "N/A"
        print(
            f"    id={r['individual_id']} island={r['island_id']} "
            f"cycles={float(r['cycles']):.1f} parent_cycles={parent_str} "
            f"from={r['recovered_from']}"
        )


if __name__ == "__main__":
    raise SystemExit(main())
