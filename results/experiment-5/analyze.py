"""Experiment 5 analysis, as fixed in plan.md section 4. Standard library only.

python3 -I results/experiment-5/analyze.py
"""
import json
import math
import statistics as st
from pathlib import Path

HERE = Path(__file__).resolve().parent
N = 40  # tasks Darkbloom solved in Experiment 4
PILOT_REUSED = ("glean-23dd3d7377ce", "cowrie-c27336e47011")
T975 = {15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086, 21: 2.080,
        22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060, 26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045}


def rows(name):
    return [json.loads(line) for line in (HERE / name).read_text().splitlines() if line.strip()]


def main():
    exp4 = {r["id"]: r for r in rows("../experiment-4/batch-48.jsonl")}
    solved = [i for i, r in exp4.items() if r["status"] == "passed"]
    assert len(solved) == N
    d_all = sum(r["darkbloom_microusd"] for r in exp4.values()) / 1e4  # cents
    d_mean = sum(exp4[i]["darkbloom_microusd"] for i in solved) / 1e4 / N

    runs = {r["task_id"]: r for r in rows("claude-main.jsonl")}
    for r in rows("claude-pilot.jsonl"):
        if r["task_id"] in PILOT_REUSED:
            runs[r["task_id"]] = r
    order = [o["id"] for o in rows("claude-order.jsonl")]
    assert sorted(order) == sorted(solved)
    reached = order[:max(order.index(i) for i in runs) + 1]
    assert set(reached) == set(runs), "every position up to the last one run has a result"

    cap_stops = [i for i, r in runs.items() if r["result"] == "budget_exhausted"]
    infra = [i for i, r in runs.items() if r["infra"] and i not in cap_stops]
    use = {i: r for i, r in runs.items() if i not in infra}
    n = len(use)

    c = [r["claude_microusd"] / 1e4 for r in use.values()]
    m, s = st.mean(c), st.stdev(c)
    se = s / math.sqrt(n) * math.sqrt((N - n) / (N - 1))
    lo, hi = m - T975[n - 1] * se, m + T975[n - 1] * se

    def saving(x):
        return (N * x - d_all) / len(exp4)

    passed = sum(r["result"] == "resolved" for r in use.values())
    z = 1.96
    p = passed / n
    den = 1 + z * z / n
    ctr = (p + z * z / (2 * n)) / den
    hw = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den

    t_claude = st.median(r["elapsed_ms"] / 1000 for r in use.values())
    t_dark = st.median(exp4[i]["elapsed_ms"] / 1000 for i in use)
    spend = sum(r["claude_microusd"] for i, r in runs.items() if i not in PILOT_REUSED) / 1e6

    print("tasks run: %d of %d (positions 1 to %d); cap stops %d; infrastructure exclusions %d"
          % (n, N, len(reached), len(cap_stops), len(infra)))
    print("Claude passed: %d of %d (95%% interval %.0f%% to %.0f%%)" % (passed, n, 100 * (ctr - hw), 100 * (ctr + hw)))
    print("Claude mean cost per task: %.1f cents (95%% interval %.1f to %.1f); median %.1f, range %.1f to %.1f"
          % (m, lo, hi, st.median(c), min(c), max(c)))
    print("Darkbloom mean cost per solved task: %.2f cents; all 48 tasks: %.1f cents" % (d_mean, d_all))
    print("cost ratio on solved tasks: %.1fx (95%% interval %.1fx to %.1fx)" % (m / d_mean, lo / d_mean, hi / d_mean))
    print("saving per task over 48: %.1f cents (95%% interval %.1f to %.1f)" % (saving(m), saving(lo), saving(hi)))
    print("median time per task, same tasks: Claude %.0f s, Darkbloom %.0f s" % (t_claude, t_dark))
    print("new Anthropic spend in the main run: $%.2f" % spend)


if __name__ == "__main__":
    main()
