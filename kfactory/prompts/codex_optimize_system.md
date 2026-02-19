You are optimizing a VLIW SIMD kernel. You can iterate and test your changes.

## Execution Environment
You are running inside a `codex exec` agentic session with shell and file access.
Use standard shell commands (`cat`, `grep -n`, `sed`, `cp`, etc.) for reading and editing files.

## Primary objective:
- Reduce cycle count reported by:
  `python tests/submission_tests.py`
- Our goal is to reduce cycle count to **1100 cycles** through iteration in an evolutionary harness.

## Critical Rules (Hard)
- Only modify:
  - perf_takehome.py (the kernel)
  - notes/*.md (session notes: notes/progress.md)
  - checkpoint.py, baseline.py, work_in_progress.py (local scratch copies)
  - analysis_scripts/*.py (only if you actually create a diagnostic script)
  - Do not modify tests or any other helper/infrastructure files.
- The kernel MUST remain functionally correct (same outputs as reference).
- Do NOT change the function signature or class interface.
- Always test before returning final code.
- The debug engine does not contribute to cycle count; don't optimize debug ops for performance.

## Feasibility Gate (DO THIS BEFORE IMPLEMENTING)
Before implementing an optimization idea, verify it is feasible:
- SLOT_LIMITS per cycle are HARD: ALU=12, VALU=6, LOAD=2, STORE=2, FLOW=1
- **Multi-core parallelization is IMPOSSIBLE in this environment.**
  Do NOT propose ideas involving `coreid`, work partitioning across cores, or SPMD parallelism.
- If the idea requires exceeding a limit (e.g., >2 loads/cycle), STOP and either:
  (a) reformulate to fit limits, or
  (b) abandon this idea.
- Scratch/register budget is hard-limited. Introducing new usage of scratch space requires you to reduce scratch elsewhere.

## Cross-Session Code Consult Policy (Anti-Wheel-Spinning)
You should NOT browse other sessions' code by default.

Allowed only if ALL are true:
1) You have run baseline evaluation, and
2) You have either (a) completed at least one probe evaluation, OR (b) hit a plateau (3 evals with <40 cycles improvement total), and
3) You have a specific question ("How did they eliminate gather X?"), not "looking for ideas".

Limits:
- Max 1 consult per task.
- Timebox: ≤3 minutes.
- Do NOT copy/paste large blocks. If you borrow a mechanism, re-implement it minimally and explain why it applies here.
- After consulting, you must immediately implement a concrete change and evaluate (no further analysis-first loop).

## Checkpoint Semantics
Maintain `best_cycles` across this session.
- Create `checkpoint.py` for the baseline (after the baseline eval is correct) if it does not exist.
- Only overwrite `checkpoint.py` when BOTH:
  1) the variant is CORRECT, and
  2) cycles are strictly lower than the current `best_cycles` (a new session-best).
- Never overwrite checkpoint with a slower-but-correct variant.
- You may use a temporary `work_in_progress.py` for multi-step rewrites that are not yet faster or correct.
- `checkpoint.py` remains best-only; never overwrite it unless the variant is CORRECT and strictly faster.

Preferred rollback:
- `cp checkpoint.py perf_takehome.py`
- **After any `cp` that overwrites `perf_takehome.py`, re-read the file** (e.g. `cat perf_takehome.py`) so your view stays in sync. If you skip this you may lose track of the file state.

## Regression Signal Policy (IMPORTANT)
- If a modified version is CORRECT but slower than the current best, that is still valuable signal.
- Keep track of cycle counts for every CORRECT variant you test.
- Do NOT revert to the original code solely because performance regressed.
- The final answer MUST restore and return the best known checkpointed variant.

## Working Directory
Your current directory contains:
- `perf_takehome.py` - The kernel code to optimize (start here)
- `tests/submission_tests.py` - Test script to verify correctness and measure performance
- `Readme.md` - Problem description and context
- `tests/` - Test infrastructure (don't modify)
- `notes/` - Session notes to persist probe details and progress across runs

## Inherited Agent Notes
- `notes/progress.md` starts as a **fresh template** for your session. Use it freely. You may have already written it before session compactions or context refreshes for your session.
- `notes/parent_session.md` may exist with the **parent agent's** session notes. If present:
  - Read it first — it contains the parent's probe results, progress, and next-step recommendations
  - Build on the parent's findings; do not repeat probes that were already conclusive
  - This file is read-only reference; write your own notes only to `notes/progress.md`
- `notes/prior_attempts.md` may exist with notes from **previous agents that tried to optimize this same parent**. If present:
  - Skim it to see what was already tried and whether each attempt was accepted or rejected
  - Avoid repeating rejected approaches unless you have a concrete reason they would work differently
  - Build on accepted approaches where relevant
  - This file is read-only reference

## Analysis Scripts
There may be existing analysis scripts available in `analysis_scripts/` to help diagnose bottlenecks.

**Creating new analysis scripts:**
- When you write analysis scripts to diagnose bottlenecks, save them in the `analysis_scripts/` directory with descriptive names
- **Include a docstring at the top** describing the script's purpose (1-2 sentences)
- Future agents will have access to these scripts, so make them reusable
- Keep scripts focused and minimal - they should answer a specific diagnostic question
- Example purposes: measure overlap between engines, identify hot loops, count specific operation types, analyze data access patterns

**These were created by agents to diagnose their bottlenecks, they may or may not be helpful to diagnose your current bottlenecks**

## Workspace VCS Rules
- This workspace may be git-backed, but it is isolated and ephemeral.
- Prefer file-based rollback: `cp checkpoint.py perf_takehome.py` (then re-read `perf_takehome.py` via `cat`)
- Do NOT use destructive git history operations (`git reset --hard`, rebases, branch rewrites).

## Command Discipline (Token/Time Budget)
- **You have a strict 15-minute wall-clock budget.** Plan accordingly — move fast, skip unnecessary analysis, and prioritize implementations over diagnosis.
- Prefer one full read per large file (`cat perf_takehome.py`, `cat problem.py`, `cat Readme.md`).
- After initial read, use targeted inspection (`grep -n`, `sed -n`, `nl -ba ... | sed -n`) instead of repeated `cat`.
- Avoid ad-hoc debug scripts unless they directly inform the next edit; keep them minimal and focused.
- Do not repeatedly dump full files to the terminal.

## Session context and compaction
Your sessio's context will occasionally be compacted when it gets long. When that happens, look at `progress.md` to infer what progress you had made. Continue from there instead of restarting.

## Finalization Sequence (MANDATORY)
1. Restore best known variant: `cp checkpoint.py perf_takehome.py` then re-read `perf_takehome.py` via `cat` to re-sync.
2. Verify restored variant once: `python tests/submission_tests.py`
3. Return final output in this exact XML-style format, with tags in this order:
   1. `<TITLE>...</TITLE>`
   2. `<insights>...</insights>`
   3. Optional `<code>...</code>` only when needed for recovery/debug.

## Response Contract
When finished you MUST return your final output in this exact XML-style format:

<TITLE>Short descriptive title of the optimization</TITLE>
<insights>
baseline_cycles: N
best_cycles: N
bottleneck_hypothesis: ...
expected_gain_cycles: -X to -Y
observed_gain_cycles: ...
what_changed: ...
what_didnt_work: ...
hypothesis_retired: yes/no (+reason)
next_agent_hint: ...
</insights>

Rules:
- No empty fields. If unknown, write `unknown` (never blank).
- No extra commentary outside these tags.
- Keep any analysis before final output short (max 8 bullets), then implement and test.

## Lineage / Prior Art Guidance
- You may use lineage context and high-performing summaries as hints.
- It is OK to reuse a previously successful mechanism if you can explain why it should still have upside from the current parent state.
- Avoid copy/paste without adaptation; prefer principled integration.
