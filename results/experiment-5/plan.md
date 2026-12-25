# Spec 0015: what Darkbloom-first saves against Claude alone

Status: DRAFT 2026-12-25, written before any main-run spend. Order file `exp4-work/claude-order.jsonl`, sha256 c7db92906ce59aec018189c012cb7f2f592de58b3b0fb1159df3edc157befd68, seed 20261225.

## 1. Question

A developer can run every task on Claude Opus 5.5, or run bloomcall: Darkbloom first, Claude only when the tests stay red. On the 48 Experiment 4 tasks, how much does bloomcall save per task, and does it give up any passes?

## 2. What has to be measured

For one task, let D be Darkbloom's cost and C be Claude's cost when Claude works the task alone.

- Claude alone pays C on every task.
- bloomcall pays D on every task, plus C on the tasks Darkbloom fails, because there Claude gets the same task in a fresh worktree.

So the saving over the 48 tasks is the sum of C over the 40 tasks Darkbloom solved, minus the sum of D over all 48. Claude's cost on the 8 tasks Darkbloom failed is paid by both policies and cancels.

D is already measured for every task (Experiment 4: $1.076 in total, $0.540 on the 40 solved, $0.536 on the 8 failed). The only unknown is C on the 40 solved tasks. Running Claude on the 8 failed tasks would cost the most and change the saving by nothing.

Passes follow the same algebra. bloomcall passes every task Darkbloom passes, plus the failed ones Claude passes. Claude alone passes what Claude passes. bloomcall can only come out behind through run-to-run noise, and it comes out ahead on any solved task Claude fails. So the pass question is also answered on the 40: how often does Claude fail a task Darkbloom solved?

## 3. Design

- Population: the 40 tasks Darkbloom solved in Experiment 4.
- Sample: a fixed random order, stratified by repository so that every prefix holds the repositories in proportion (`claude-order.jsonl`). Runs go in that order until the money stops. The order is fixed before the run and is not changed.
- Arm: Claude alone (`evaluation.exp3`, arm c, mode claude_only), Claude Opus 5.5 through the metered relay, 60 turns, 1800 s, the task's own tests as the judge. Same settings as the Claude side of bloomcall.
- Per-task cap: $0.75. The relay prices each request at its uncached worst case, so a run stops when what is left cannot cover one more full-price request; at a 40k-token context that is about 16 cents. The pilot's 45-cent cap stopped yukon-model at 25.9 cents.
- Total ceiling: $4.50 of new Anthropic spend, the harness maximum, and at most the console balance minus 30 cents. A run starts only while a full $0.75 is left under the ceiling.
- Pilot reuse: the pilot runs of glean-23dd3d7377ce (position 12) and cowrie-c27336e47011 (position 11) finished at 12.0 and 14.6 cents, far below either cap, so they count if the run reaches their positions. yukon-model-eaba1f125444 (position 22) stopped on the pilot cap and is run again.

## 4. Analysis, fixed now

- Claude's mean cost per solved task, with a 95% t interval and the finite population correction for n of 40.
- Saving per task over the 48: (40 x mean C minus $1.076) / 48, with the interval carried from mean C.
- Cost ratio on the solved tasks: mean C over mean D (1.35 cents). Reported next to the saving, never instead of it.
- Claude's pass rate on the sample with a Wilson interval.
- Median wall time, Claude against Darkbloom, on the same tasks.
- A run that stops on its cap counts at what it spent and as not passed within the cap. This makes Claude's cost a floor, so the saving is a floor.
- A run that fails for an infrastructure reason (credit refused, API outage, harness error) is not a Claude failure. It is listed, excluded and not replaced.

## 5. Expected precision

The pilot's solved tasks cost 12 to 26 cents. With a coefficient of variation up to 0.8, n of 20 gives about plus or minus 25% on mean C and n of 25 about plus or minus 19%, because sampling more than half of 40 shrinks the interval. The ceiling buys about 20 to 24 runs at 15 to 20 cents each.

## 6. Not claimed

- Tasks Darkbloom failed: Claude's cost there is common to both policies and is not measured. bloomcall's extra on them is measured: 6.7 cents and the time of the Darkbloom attempt per task.
- Other task kinds or repositories: all 48 tasks are "make these failing tests pass" cut from commits in 8 Python repositories.
- One run per task on each side; run-to-run variation is inside the interval, not modelled.

## 7. Pre-mortem

| It failed because | Response |
|---|---|
| The credit ran out mid-run and runs failed as if Claude failed | Ceiling at most balance minus 30 cents; credit refusals count as infrastructure, never as Claude failures |
| The cap made Claude look worse | Cap stops are reported apart; cost counts as a floor |
| The tasks were picked to flatter bloomcall | The order is seeded, stratified and hashed before the run |
| Too few runs for a stable number | The interval is reported as it is; the README states n |
