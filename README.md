# KernelFactory

This package runs a multi-population evolutionary search trying to optimize for lower cycles in the `perf_takehome.py` file from the [Antrophic takehome test](https://github.com/anthropics/original_performance_takehome/blob/main/perf_takehome.py).

Most of this was coded with coding agents and hasn't been reviewed extensively; so please keep that in mind when using or depending on KernelFactory.

## Environment

- Python: `3.11` (see `.python-version`)
- Dependency lock: `requirements.txt` (currently `PyYAML==6.0.2`)

Quick setup:

1. Make sure at least one coding agent CLI is installed and logged in:
   - `codex` (for Codex backend)
   - `claude` (for Claude backend)
2. Pull the baseline take-home repo from Antrophic:

```bash
bash pull_original_takehome.sh
```

3. Create a Python environment and install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -r requirements.txt
```

4. Set up your run config YAML:

```bash
cp kfactory.public.yaml my-run.yaml
# edit my-run.yaml to choose backend_weights and model settings
```

## Commands

Quick explainer:

- `run`: start a brand new evolutionary run and create a new `runs/<run_id>/` folder.
- `resume --latest`: continue the most recently updated run.
- `resume --run-id <run_id>`: continue a specific run by ID.
- `recover`: scan worktrees for abandoned checkpoints and try to recover valid individuals (typically useful if you interupt a run mid session but want to recover any checkpoints)
- `recheck-rejected`: re-evaluate rejected individuals (useful after evaluator changes).
- `dashboard`: launch the local web UI for inspecting runs, tasks, individuals, and session logs.

Start a new run:

```bash
python -m kfactory run --config /Users/robertmiller/Documents/Github/kernel-factory/my-run.yaml
```

Resume most recent run:

```bash
python -m kfactory resume --latest
```

Resume a specific run:

```bash
python -m kfactory resume --run-id <run_id>
```

Launch dashboard for run inspection:

```bash
python -m kfactory dashboard --latest
```

## CLI Log Format

CLI logs use compact event-first records for easier scanning:

- `run.started`, `run.completed`, `resume.reclaimed`
- `mutate.start`, `mutate.backend_done`, `mutate.eval_done`, `mutate.finish`

Fields are emitted as `key=value` pairs to keep grep/sorting simple.
When stderr is a TTY, logs are colorized by level/event/status; set
`NO_COLOR=1` to force plain output.

## Run folder structure

Each run is isolated under:

`/Users/robertmiller/Documents/Github/kernel-factory/runs/<run_id>/`

with:

- `evolution.sqlite`
- `template_repo/`
- `worktrees/`
- `logs/`
- `run_config.yaml`
- `run_state.json`

## Dashboard

The dashboard is a local web UI for:

- Run-level summary stats (best cycles, status, queue health, counts)
- Population progression and generation-by-generation view
- Individual browsing and deep inspection (evaluation, lineage, source)
- Workspace session browsing and backend session log viewing
  - Includes a timeline mode for stdout JSONL logs (grouped
    exploration steps and compact command/output cells)
  - Running sessions can infer backend log files (Codex/Claude) before
    individual metadata is persisted; if no files exist yet, the viewer shows a
    pending-message state

API + static UI are served from the harness process and read directly from
`runs/<run_id>/evolution.sqlite` plus per-run `logs/`.

## Prompt templates

Editable prompt templates live in:

`/Users/robertmiller/Documents/Github/kernel-factory/kfactory/prompts/`

## Telemetry Views

The run DB now exposes compact telemetry views so you can inspect agent/task
effectiveness with one `sqlite3` command.

```bash
sqlite3 runs/<run_id>/evolution.sqlite "
SELECT * FROM v_run_telemetry WHERE run_id = '<run_id>';
SELECT * FROM v_optimize_task_telemetry
WHERE run_id = '<run_id>'
ORDER BY deferred_wait_lineage_events DESC, claimed_events DESC
LIMIT 20;
"
```
