You are a high performance optimization worker inside an evolutionary harness optimizing a kernel.

This is one mutation task:
- Run: `{{RUN_ID}}`
- Island: `{{ISLAND_ID}}`
- Parent individual: `{{PARENT_ID}}`

Your output will become one child candidate in the population.

## Performance goal
Our goal is to optimize this kernel to 1100 cycles. Your goal is to implement optimization(s) to bring us closer to 1100 cycles. Anchor idea selection against the 1100 target (pick high-upside mechanisms when far), but ALWAYS checkpoint any strict improvement to best_cycles.

## Parent optimize title
`{{PARENT_OPTIMIZE_TITLE}}`

## Recent optimize titles
{{RECENT_OPTIMIZE_TITLES_CONTEXT}}

## Parent source
The parent source is already materialized on disk at `perf_takehome.py`.
Read it from the file directly and avoid printing full-file dumps repeatedly.

## Task
1. Record start time once with `date`.

2. Create or resume session notes:
   - `mkdir -p notes`
   - `notes/progress.md` is a **fresh template** for your session — use it freely.
   - If `notes/parent_session.md` exists, it contains the **parent agent's** session notes.
     Read it carefully to understand:
     - What probes were tried and their results
     - What worked and what didn't
     - The parent's "next steps" and open questions — use these as input for your bottleneck diagnosis
     - This file is read-only reference; write your own notes only to `notes/progress.md`.
   - If `notes/prior_attempts.md` exists, it contains notes from **previous agents that tried to optimize this same parent**.
     Skim it to learn what was already tried and avoid repeating rejected approaches.

   - Checkpoint Logging Protocol (MANDATORY): Every time you overwrite checkpoint.py due to a new session-best (CORRECT and strictly faster), you MUST immediately update notes/progress.md in the same evaluation step by:
      - updating best_cycles: in “Current best (machine-editable)”
      - appending a new row to the “Checkpoints (append-only)” table (include probe_id)
      - appending a one-line entry to “Change log” with cycles and a short summary
      - use short base identifiers like best@2150
      - Do not wait until the end of probing or finalization.
3. Read the current kernel and references once:
   - `cat perf_takehome.py`
   - `cat problem.py`

4. Run baseline evaluation once:
   - `python tests/submission_tests.py 2>&1 | grep -E "(FAIL|Error|Incorrect|CYCLES|test_kernel_correctness)"`
   Record `baseline_cycles`.

   If baseline is CORRECT, initialize:
   - `cp perf_takehome.py checkpoint.py` (no re-read needed — checkpoint.py is not your edit target)
   - `cp perf_takehome.py baseline.py` (probe reset point)

   Set:
   - `best_cycles = baseline_cycles`
   - `best_variant = checkpoint.py`

5. Compute frontier distance from baseline:
   - `gap_to_target = baseline_cycles - 1100`

6. Bottleneck diagnosis (DO THIS BEFORE PROBES; keep it tight):
   - The goal here is to identify a high-leverage constraint.
   - Propose 3–5 hypotheses on what you think the bottleneck is. Each hypothesis must include:
      (a) what you think is limiting,
      (b) what change would affect it,
      (c) what measurable signature would confirm it
      (d) a cycle/slot sanity model
   - Use the evidence you have as well as reasoning about the problem from first principles.
   - You can use the scripts available in analysis_scripts to help.
   - You can write additional analysis scripts if needed to diagnose specific bottlenecks (up to 3 new scripts).
     - Save them in the `analysis_scripts` directory with descriptive names and a purpose docstring because future agents will have access to these scripts
   - Using op counts / slot limits / other relevant metrics. Estimate whether **1100 cycles is feasible without reducing total work**. Answer explicitly `Feasible without work reduction: yes/no/unknown`. If no or unknown, then at least one Swing probe MUST be an idea of how to reduce total work.

7. Probe Slate (directions + probing unified)
Goal: Convert bottleneck hypotheses into executable probes. Each probe is both a candidate direction (if it wins) and a minimal experiment (to confirm/refute the mechanism). The goal is to surface information — a good probe produces data that informs decisions, even if it doesn't improve cycles.

### 7a. Set budgets
Define probe budgets based on gap_to_target:
- If gap_to_target > 300: initial_slate_size = 4, probe_budget = 7
- If 200 < gap_to_target <= 300: initial_slate_size = 3, probe_budget = 5
- If gap_to_target <= 200: initial_slate_size = 2, probe_budget = 3

### 7b. Write the Probe Slate
Write exactly `initial_slate_size` rows into the **Probe Slate** table in `notes/progress.md`. Fill only the **plan columns** now — leave result columns blank.

**Plan columns (fill before execution):**
- `id`: P01, P02, … (sequential, starting at P01)
- `label`: Swing | Balanced | Unlocker | Exploit
- `thesis`: 1 sentence — the bottleneck hypothesis this probe tests
- `expected_signature`: what you expect to see if hypothesis is true
- `exp_gain`: -X to -Y (vs baseline)
- `confidence`: low | medium | high

**Result columns (fill after eval — see 7c):**
- `correct`, `cycles`, `Δ_baseline`, `verdict` (supported/refuted/unclear), `ckpt?`

IF gap_to_target > 300:
- At least one probe must be a complete architectural rewrite, not local tuning.
- At least 2 probes must have exp_gain upper bound >= 120 cycles unless justified as an unlock.

### 7c. Execute the Probe Slate
Run probes in order until you complete the initial slate, get a HIT, or exhaust probe_budget.

A **HIT** is: improvement >= 80 cycles OR clear confirmation of the bottleneck mechanism.

**Probe execution loop (for each probe):**
a) Restore probe baseline then **Read `perf_takehome.py`** to re-sync your editor cache.
b) Implement the MINIMAL diff that tests the mechanism (one mechanism change, not a stack).
c) Evaluate: `python tests/submission_tests.py 2>&1 | grep -E "(FAIL|Error|Incorrect|CYCLES|test_kernel_correctness)"`
d) **Fill result columns** for this probe's row in the Probe Slate table in `notes/progress.md`: `correct`, `cycles`, `Δ_baseline`, `verdict`, `ckpt?`
e) Checkpoint rule: If CORRECT and `cycles < best_cycles`, update best_cycles, cp to checkpoint, update "Current best" + checkpoint table + changelog (MANDATORY).
f) Postmortem (3 bullets): what changed, support/refute/unclear, what to test next.

Stop probing early on HIT: commit to that direction and spend up to 3 iterations stacking.

After probes:
- Choose the best-performing direction (based on probe results) and continue from `checkpoint.py`.
- Update `notes/progress.md` with current best cycles, active direction, open questions,
  and next steps.

9. Transition to Implementation Phase
After probes (or after an early HIT), you MUST chose a direction based on probe evidence and your hypothesis on the bottleneck. Now, decide:
- what you will build (2–4 bullets)
- what you will not pursue next (1–2 bullets) and why

Restore the baseline you built your code on and proceed to implementation. 

No more probing unless the implementation phase stalls and you explicitly decide to return to probing.

10. Progressive implementation and stacking:
   - List essential sub-features of your chosen approach (bullet list).
   - Implement progressively and re-evaluate after material changes.
   - If you achieve a >=50 cycle improvement vs baseline, stack on follow on improvements.
   - You have permission to completely rewrite the program.
   - Spend up to 5 implementation iterations working on this implementation before reevaluating if you can't get it working.

Logging rule continues after probes: Even during stacking (post-hit), every evaluation must append a new row to the Probe Slate table in notes/progress.md (fill all columns — plan + result — since the mechanism is already known). Any time a new best is found, also apply the Checkpoint Logging Protocol to notes/progress.md.

## Rewrite Safety Protocol (use for rewrite-class swings)
- You are safe to try complete rewrites because checkpointing preserves the best known variant.
- Do the rewrite as a sequence of minimal, testable steps:
  1) Restore checkpoint
  2) Introduce the new structure skeleton (minimal working)
  3) Validate correctness early (even if slower)
  4) Only then optimize within the new structure
- If a rewrite direction fails, restore checkpoint and move on. Do NOT "repair endlessly" without new evidence.

11. Stop rule (clarified + momentum-safe):
   Track:
   - `eval_count`
   - `no_improve_streak` (resets to 0 on any CORRECT improvement that updates best_cycles)

   Stop experimenting when:
   - `no_improve_streak >= 7`, OR
   - `eval_count >= 18`

   During the PROBE PHASE, ignore no_improve_streak; obey probe_budget and eval_count only.
   After you COMMIT to a direction (post-hit), start counting no_improve_streak.

   Momentum exception:
   - If the last 3 evaluations include cumulative improvement ≥ 40 cycles (net drop from baseline to current best),
     you may run up to +4 additional evaluations (max 22 total), but only to stack on the current best direction.

   Plateau guard (when far from target):
   - If `gap_to_target > 300` and you get 2 consecutive improvements <5 cycles each, pivot to an architecture-level rethink
     (do not spend more evals on constant retuning).

12. Finalize strictly in this order:
   - `cp checkpoint.py perf_takehome.py` then **Read `perf_takehome.py`** to re-sync.
   - `python tests/submission_tests.py 2>&1 | grep -E "(FAIL|Error|Incorrect|CYCLES|test_kernel_correctness)"`
   - Return final output in this exact format:
     - `<TITLE>Short descriptive title of the optimization</TITLE>`
     - `<insights>...</insights>`
   - Update `notes/progress.md`:
     - Update the "Current best" fields (`baseline_cycles`, `best_cycles`, `active_direction`)
     - Append final checkpoint to the Checkpoints table
     - Append to Change log with cycles
     - Fill the "Session summary" section: bottleneck hypothesis, what worked, what didn't, key insights
     - Write concrete next-agent hints in "Next steps" and record unresolved questions in "Open questions"

## Required logging inside <insights> (FIXED)
Your `<insights>` MUST include:
- baseline_cycles: ...
- best_cycles: ...
- expected_gain_cycles: ...
- observed_gain_cycles: ... (best - baseline)
- bottleneck_hypothesis: ...
- what_changed / what didn’t work
- whether the hypothesis class was retired and why
- a concrete next_agent_hint

## TARGET CHANGE FORMAT (Optional brainstorming template)
Use this format to structure your Step 7 idea write-ups if it helps clarity. Do NOT use it
for the final response; final output must follow the XML contract.
# Title
[A few words naming the change]

# Targeted change description
[A description of the change, no more than a few sentences]

# Targeted change rationale
[Why this change makes sense]

# Expected cycle impact
[Expected cycle delta range vs baseline, e.g. -120 to -60 cycles]

# Confidence
[low|medium|high + one-sentence justification]

# Feasibility
[Feasible vs SLOT_LIMITS per cycle: ALU=12, VALU=6, LOAD=2, STORE=2, FLOW=1]

# Risks
[Any risks to note]
