# Prompt Templates

This folder contains editable prompt templates for the evolutionary harness.

Files:
- `optimize_user.md`: user prompt used for individual optimization tasks (default / Claude).
- `optimize_system.md`: system prompt for optimization tasks (default / Claude).
- `codex_optimize_system.md`: Codex-specific system prompt for optimization tasks.
- `codex_optimize_user.md`: Codex-specific user prompt for optimization tasks.
- `notes_progress_template.md`: A template for notes that is copied into agents' workspace.

## Prompt context

These are prompts that I iterated to over time. The core behaviors that they were trying to get out of models were:
- Think about how to deliver substantive cycle reductions instead of tweaking around the margins. A 10 cycle reduction at 8,000 cycles is likely going to get overwritten when the entire architecture changes anyway.
- Taking notes, so the next agent can build off their insights.
- Gather evidence and derisk changes with "probes"

In the extend I found that the agents would follow the structure reasonably well up until they found a probe that worked. The idea behind probes was to make targetted changes that would deliver information. Then that information could be used to make larger changes which would actually deliver cycle reductions. In the end though agents would just probe until they found something that reduced cycles, and then they'd just deliver that. Even if this wasn't my intended behavior behind the structure it did work. So I went with it.

## Backend-Prefixed Prompts

For a bit I was thinking that I needed slightly different prompts for different agents, as Codex and Claude reacted differently. I started towards implementing this but ended up moving ahead without much divergence. I think it's still optimal, but I didn't find it necessary in the end.

Prompt files can be specialized per backend using the naming convention
`{backend}_{base_name}.md`. The renderer tries the backend-prefixed file first
and falls back to the generic file when no prefixed version exists.

Resolution order (e.g. for `optimize` with backend `codex`):
1. `codex_optimize_system.md` → `optimize_system.md` → `""` (system is optional)
2. `codex_optimize_user.md` → `optimize_user.md` → `optimize.md` (legacy)

Claude uses the generic (un-prefixed) files directly — no `claude_` prefix files
are needed. Only create a `{backend}_` prefixed file when the backend genuinely
requires different tooling references or execution strategy.