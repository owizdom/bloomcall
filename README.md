# bloomcall

bloomcall runs a coding agent on Darkbloom, the network of idle Macs that serves open models, and calls Claude only when Darkbloom's attempt leaves your tests red. You give it a task and a test command. It gives you back a patch, and tells you what each model cost.

On 48 recent tasks from eight of my repositories, Darkbloom alone got the tests passing on 40, for $1.08 in total.

The design, the economics and the measurements are written up in a four-page report, [Bloomcall: Executable Tests Let Coding Agents Start on Decentralized Inference](paper/main.pdf).

## Where it stands

Each experiment answered the question the one before it raised, and the tool grew out of the answers.

| Experiment | Question | Answer |
|---|---|---|
| [5](#experiment-5-claude-alone-on-the-same-tasks) | What does starting on Darkbloom save against Claude alone? | 13.6 times cheaper on the tasks Darkbloom solves, 13.1 cents a task saved, no passes lost |
| [4](#experiment-4-eight-repositories) | Does it hold beyond one repository? | 40 of 48 tasks from eight repositories on Darkbloom alone, $1.08 in total |
| [3](#experiment-3-code-newer-than-the-models) | On code newer than the models, can Darkbloom do Claude's work? | qwen4 passed 8 of 8 at $0.0041 a task; Claude Opus 5.5 passed 7 of 8 at $0.17 |
| [2](#experiment-2-darkbloom-first-claude-on-handoff) | Does starting on Darkbloom and handing off to Claude save money? | 54 to 55 of 60 Django bugs fixed at 60 to 65% of Claude's cost |
| [1](#experiment-1-can-darkblooms-models-drive-an-agent) | Can Darkbloom's models drive an agent at all? | 67 of 71 multi-step tasks solved across six models, for about 7 cents |

As of December 2026 the tool works end to end on macOS and, with bubblewrap, on Linux. It runs single tasks and batches under one budget, runs batch jobs side by side, and holds a hard spending cap on both models. Next is running each attempt inside Darkbloom's own sandboxes, so that one job pays Darkbloom for the machine as well as the model. That step waits on access to Darkbloom's compute.

## Using it

You need macOS or Linux, Python 3.9 or later, Claude Code on your PATH and a Darkbloom API key. An Anthropic key is optional.

On Linux the sandbox is bubblewrap, version 0.4 or later, found on your PATH. If it is missing, or the kernel will not let it create namespaces, the run stops before anything is spent. Inside Docker, bubblewrap needs the container to allow user namespaces: start it with `--security-opt seccomp=unconfined --security-opt apparmor=unconfined --security-opt systempaths=unconfined`. That combination was checked on Docker 29.4.1 with bubblewrap 0.9.0.

```
pipx install git+https://github.com/owizdom/bloomcall
export DARKBLOOM_API_KEY=...
export ANTHROPIC_API_KEY=...        # optional
cd your-repo
bloomcall --test 'pytest -q' 'Make the failing empty-input tests pass.'
```

Claude Code first works the task on a Darkbloom model (qwen4-35b-a3b) in a fresh git worktree of your repository at the current commit. Your test command then runs in that worktree, and it is the only judge. If the agent errored, changed no source file or left the tests failing, Claude Opus 5.5 gets the same task once, in its own worktree. Without an Anthropic key the run stops after Darkbloom. The passing change is saved as a patch, and `--apply` puts it on your checkout. At the end you see what each side cost and how long it took.

The options are `--budget USD` (default 3.00), `--max-turns N` (default 60, up to 200), `--timeout SECONDS` per attempt (default 1800) and `--apply`.

### Batch mode

`bloomcall batch jobs.jsonl --budget 5 --per-job-budget 0.20` runs a list of jobs in order under one total budget. Each line of the file is a JSON object with `task` and `test`, and optionally `repo` and `id`. Each job runs exactly as a single run would.

The output folder gets one directory per job with its record and patch, a `results.jsonl` line per finished job, and a `report.md` with the totals. If a batch is interrupted, rerunning the same command with the same `--out` picks up where it stopped: finished jobs are not run again, and what they spent still counts against the budget. A job that no longer fits in the budget is skipped, and the batch exits with code 4.

`--jobs N` runs up to N jobs at once and defaults to 1; 4 is a sensible start on a laptop. The budget counts every running job at its full per-job cap, so the total cannot be exceeded even if all of them spend everything.

### What it refuses to do

- Write to your checkout without `--apply`. Each attempt runs in its own git worktree, under a sandbox (sandbox-exec on macOS, bubblewrap on Linux) that cannot write your checkout, its `.git` or your home directory.
- Start on a dirty repository or an unusual git setup. It checks before spending anything.
- Show an API key to the agent, your test command, its records or its output. Claude talks to a local relay that holds the real key, and the agent's sandbox can reach only that relay or the Darkbloom bridge, never the internet.
- Send a request whose worst-case cost does not fit in what is left of `--budget`. For Claude the worst case is the input, counted by Anthropic's free token count and priced at the highest rate the request can incur, plus the longest reply it allows. When that does not fit, the reply limit is lowered, and below 1,024 tokens the request is refused. If a provider ever bills more than its own usage figures said, the run stops and the record shows the real amount.
- Call a task solved. It says the tests passed, and a green patch can still be wrong, so read it.

Claude's prices are Anthropic's list as of 3 November 2026, in one table in `bloomcall/claude_relay.py`. 1,379 offline tests cover the tool. Use it on code you can afford to have an agent modify.

## Experiment 5: Claude alone on the same tasks

Experiment 4 showed what Darkbloom does alone. The question a developer asks is what starting there saves against sending every task to Claude.

For one task, bloomcall pays Darkbloom, and pays Claude too when Darkbloom fails. Claude alone pays Claude every time. On the tasks Darkbloom fails, Claude gets the same task in a fresh worktree either way, so that cost lands on both bills and cancels. The saving is Claude's cost on the 40 tasks Darkbloom solved, minus the $1.08 Darkbloom cost across all 48, and Claude's cost on the 40 was the only number missing.

The plan was written before the run, in [`plan.md`](results/experiment-5/plan.md). It fixed a random order of the 40 tasks, stratified so any prefix holds the repositories in proportion, and Claude Opus 5.5 worked through it alone under the same 60-turn limit, sandbox and tests as the judge. Each task had a 75-cent cap and the run had $4.50, which reached 22 of the 40. Two of the 22 come from the pilot, which the plan allowed because they finished far below its 45-cent cap. No run hit its cap or failed for an infrastructure reason.

| | Result on the 22 |
|---|---|
| Claude alone passed | 22 of 22 (95% interval 85% to 100%) |
| Claude's mean cost per task | 18.4 cents (95% interval 14.7 to 22.0) |
| Darkbloom's mean cost per solved task | 1.35 cents |
| Cost ratio on the tasks Darkbloom solves | 13.6 times (95% interval 10.9 to 16.3) |
| Saving per task across all 48 | 13.1 cents (95% interval 10.0 to 16.1) |
| Median time per task | Claude 51 s, Darkbloom 119 s |

The intervals use the finite population correction, because 22 of 40 is more than half the population.

Starting on Darkbloom keeps every pass Claude would get, at about a fourteenth of the cost, and takes roughly twice as long per task. On the 8 tasks Darkbloom fails, bloomcall costs 6.7 cents more per task than Claude alone, plus the time of the Darkbloom attempt. Claude failed none of the 22, so on this set bloomcall saves money and gains no passes.

The tasks are all "make these failing tests pass", cut from commits in eight Python repositories, with one run per task on each side. `python3 -I results/experiment-5/analyze.py` recomputes every number above from the run records in [`results/experiment-5/`](results/experiment-5/).

## Experiment 4: eight repositories

Experiment 3's 8 of 8 came from a single repository, so the obvious question was whether it would hold on other code. I cut tasks the same way from eight of my public repositories, using commits from 1 July 2026 on that added tests together with the code that makes them pass. The agent gets the code from before the commit plus the new tests, and has to make the tests pass without editing them. Of 61 tasks cut, 48 passed the check that they fail before the commit and pass after it. All 48 ran as one batch on qwen4-35b-a3b, Darkbloom only, one attempt each, with a 20-cent cap per task.

| Repository | Tests passed |
|---|---|
| glean | 8 of 8 |
| yukon-model | 8 of 8 |
| culprit | 2 of 2 |
| wilt | 1 of 1 |
| rung | 5 of 6 |
| cowrie | 5 of 7 |
| pester | 3 of 4 |
| pollen | 8 of 12 |
| All | 40 of 48 (83%; 95% interval 70% to 91%) |

The batch cost $1.08. The median task cost 0.7 cents and took about four minutes, and no patch touched a test file.

All eight failures ended the same way: the agent was still working when it reached the 60-turn cap, and every request it made had been answered. When I reran those eight with room for 120 turns, six passed. Four of them needed 94 to 130 turns, and two finished in under 20, which says a single attempt per task carries real run-to-run spread. The other two, both from pollen, used up their 20 cents at around 115 turns without getting there.

Handing those failures to Claude exposed a gap in the tool. Claude Code checks its own budget after each turn, so one large turn spent 37.8 cents against a 24.1-cent allowance, and that is why Claude now goes through the relay described above. Rerun through the relay on the two hard pollen tasks with a 40-cent cap, one passed on Darkbloom this time. On the other, Claude spent 25.5 cents over 13 requests before the relay refused the next one, and the run ended at 28.5 cents, inside its cap, without passing.

My read is that qwen4 on Darkbloom handles most small, well-tested changes on its own. The open question is the hard tail, which is where Claude is supposed to earn its price, and one capped run is not enough to say whether it does. The records are in [`results/experiment-4/`](results/experiment-4/).

## Experiment 3: code newer than the models

Eight tasks were cut from yukon-model commits made after both models' training cutoffs, built the same way as in Experiment 4. Both models ran through the tool with the same prompt, sandbox and limits.

| Agent | Tests passed | Mean cost per task | Median time |
|---|---|---|---|
| qwen4-35b-a3b on Darkbloom | 8 of 8 | $0.0041 | 97 s |
| Claude Opus 5.5 | 7 of 8 | $0.1665 | 49 s |

Every Darkbloom patch changed only source files. Claude's one miss ran over that run's 30-cent cap, the same gap that Experiment 4 later closed. Because qwen4 passed all eight, the tool never needed Claude, so starting on Darkbloom cost about 2.5% of running Claude alone. (The first model I tried, nemotron-3.5-super, passed 3 of 8. It spends most of its output on hidden reasoning, and a 120-second request limit was cutting its long answers off. Request time now scales with the answer length, and qwen4 is the default.)

This was one run per task on one repository, so it was a strong first signal more than a measurement, and Experiment 4 was the follow-up. The records are in `results/experiment-3/`.

## Experiment 2: Darkbloom first, Claude on handoff

![Starting on Darkbloom cut the cost of a bug fix 35 to 40%](chart/experiment-2.png)

Before the tool existed, I measured the idea on saved runs. The tasks were 20 Django bugs from SWE-bench Verified, picked with a fixed random seed and judged by the hidden tests their real fixes had to pass. Claude Code worked each bug once on Claude Opus 5.5, and three times on nvidia-nemotron-3.5-super served by Darkbloom, with the same prompt, tools, 60-turn limit and no-network sandbox. Handoff rules were then applied to the finished attempts: a bug handed to Claude costs the Darkbloom attempt plus Claude's run on it.

| Policy | Solved | Cost per bug | Cost vs Claude alone (95% CI) |
|---|---|---|---|
| Claude only | 19/20 | 8.2¢ | 1.00 |
| Darkbloom, hand off when it gives up | 54/60 | 4.9¢ | 0.60 [0.30, 0.85] |
| Darkbloom, hand off on failure or broken tests | 55/60 | 5.4¢ | 0.65 [0.30, 0.95] |
| Darkbloom, perfect handoff | 57/60 | 5.6¢ | 0.69 [0.36, 0.95] |
| Darkbloom only | 48/60 | 2.8¢ | 0.35 [0.26, 0.42] |

Giving up means the agent ended with an error or changed no source file, and broken tests means Django's existing tests stopped passing. The perfect handoff hands off exactly when the hidden tests fail, which no real system can see, so it marks the best any rule could do. Intervals come from resampling the 20 bugs.

Both practical rules stay below Claude's cost even at the top of their intervals, and they give up 3 to 5 points of solve rate for it. The Darkbloom costs are what Darkbloom billed: the account balance fell by $2.06, and the calls priced from returned usage add up to $2.04, so the 167 calls that ended in a rate limit or timeout were not charged. Some wrong fixes did get through. The give-up rule accepted 6 fixes that looked finished and failed the hidden tests, and checking Django's existing tests caught one of them. Darkbloom attempts were also slower, with a median of 247 seconds against 30 for Claude, and three bugs (django-14792, 14315 and 15252) were out of nemotron's reach on every attempt.

Twenty bugs from one repository give wide intervals, only one Darkbloom model ran the main set, and Claude ran each bug once, so its 19 of 20 is the least certain number here. One attempt, django-15554 rep 1, ran 2,258 seconds before the 30-minute cap existed; under the cap, Darkbloom alone solves 47 of 60 and the perfect handoff costs 0.72 of Claude, while the practical rules do not change.

## Experiment 1: can Darkbloom's models drive an agent?

![Darkbloom models solved 67 of 71 agent tasks](chart/bloomcall.png)

This began as an attempt to run a 27B coding model on a 16 GB Mac. At 2-bit it managed 0.4 tokens per second, about 200 seconds per tool call. The same Qwen3.8-27B base model on Darkbloom answered the same two requests in 2.1 and 2.3 seconds, so the question became whether Darkbloom's models can be the brain of an agent.

| Model | Single-turn tool calls | Multi-turn tasks solved |
|---|---|---|
| Qwen3.8-27B (4-bit, MTP) | 10/10 | 12/12 |
| gemma-4-26b | 10/10 | 12/12 |
| glm-5.3-flash | 10/10 | 12/12 |
| qwen3.5-35b-a3b | 10/10 | 11/12 |
| qwen3.6-35b-a3b | 10/10 | 11/12 |
| gpt-oss-20b | 10/10 | 9/11 |

The single-turn test sent ten requests that each need one of six agent tools (read, write, edit, shell, grep, glob), and counted a pass when the model returned a structured call to an offered tool with its required arguments. The multi-turn test ran six small coding tasks twice each: fixing a bug without touching its tests, reading a config value, counting CSV rows, renaming a function across three files, finding a planted AWS key next to a decoy, and fixing a SQL injection. Every tool call ran for real, confined to the task folder with no network, and a judge checked the files on disk afterwards.

Across 308 tool-using turns, no model called a tool that did not exist or left out a required argument, and single-turn requests took 1.4 to 5.8 seconds end to end. Two of the misses were model behaviour: qwen3.5 renamed the function in two of three files and reported it done, and qwen3.6 found the real key, then stopped without writing it down. The other two were gpt-oss-20b returning a tool call as raw Harmony text instead of a structured call, and an intermittent HTTP 422; both have replay scripts in `repro/`. The tasks are small and ran twice each, so this shows the agent loop works on Darkbloom, not which model is best.

## Reproduce

Experiments 3 and 4 cut and check their tasks with `evaluation/exp3.py` (`candidates`, `prepare` and `validate`), and Experiment 4 ran them with `bloomcall batch`. Experiment 5 ran Claude alone with `evaluation/exp3.py run --arms c`, one task file at a time in the order of `results/experiment-5/claude-order.jsonl`. Every run record behind the numbers above is in `results/`.

Experiment 1 needs Python 3 and a Darkbloom key in a file named by `HEARTH_API_KEY_FILE`:

```
python3 -I bench/test_mt.py
HEARTH_API_KEY_FILE=~/.config/hearth/darkbloom.key python3 -I bench/at0.py results/single-turn/MODEL https://api.darkbloom.dev/v1 0 MODEL
HEARTH_API_KEY_FILE=~/.config/hearth/darkbloom.key python3 -I bench/mt.py results/multi-turn/MODEL https://api.darkbloom.dev/v1 MODEL 2
python3 -I bench/rescore.py results/multi-turn
HEARTH_API_KEY_FILE=~/.config/hearth/darkbloom.key python3 -I repro/replay.py harmony_leak
```

Experiment 2's attempts are in `results/experiment-2/`, with each attempt's Darkbloom call ledger in `ledgers/` and its code change in `diffs/`. The chart comes from `python3 -I chart/make_chart_exp2.py results/experiment-2/report.billed.json chart/experiment-2.svg`.

The tool's own tests run with `uv run --no-project --with pytest pytest -q`.

## Links

- The report: [paper/main.pdf](paper/main.pdf), built from `paper/main.tex`; `paper/figures.py` draws the charts from `results/`
- Darkbloom: https://darkbloom.dev
- Darkbloom on GitHub: https://github.com/Layr-Labs/d-inference
- SWE-bench Verified: https://www.swebench.com
