"""Experiment 3 report: per-arm figures, task-level bootstrap ratios, recommendation, Markdown.

Money is summed as integers. The judge is the task's own tests: a run passes when its tests passed
and it did not edit them. Infrastructure failures are counted apart and excluded from every rate.
"""
import json
import random
import sys
from fractions import Fraction
from typing import Any, Dict, List, Optional

ARMS = ("d", "cascade", "c")
COST_CONDITION = "cost_80_percent"
INTERVAL_CONDITION = "interval_upper_bound"
PASS_CONDITION = "pass_rate_within_five_points"


def _cost(row: Dict[str, Any]) -> int:
    return int(row["darkbloom_microusd"]) + int(row["claude_microusd"]) + int(row["unknown_microusd"])


def _passed(row: Dict[str, Any]) -> bool:
    return bool(row["tests_passed"]) and not row["tests_edited"]


def _round_div(total: int, count: int) -> int:
    return (2 * total + count) // (2 * count)


def _median(values: List[int]) -> Any:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return ordered[mid]
    total = ordered[mid - 1] + ordered[mid]
    return total // 2 if total % 2 == 0 else total / 2


def _p95(values: List[int]) -> Optional[int]:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    rank = -((-95 * n) // 100)  # ceil(0.95 n), nearest rank
    return ordered[rank - 1]


def _arm(rows: List[Dict[str, Any]], arm: str) -> Dict[str, Any]:
    mine = [r for r in rows if r["arm"] == arm]
    counted = [r for r in mine if not r["infra"]]
    n = len(counted)
    passed = sum(1 for r in counted if _passed(r))
    total = sum(_cost(r) for r in counted)
    out = {
        "runs": n,
        "passed": passed,
        "pass_rate": (passed / n) if n else 0.0,
        "tests_edited": sum(1 for r in counted if r["tests_edited"]),
        "infra": len(mine) - n,
        "mean_cost_microusd": _round_div(total, n) if n else None,
        "cost_per_passed_microusd": _round_div(total, passed) if passed else None,
        "median_ms": _median([int(r["elapsed_ms"]) for r in counted]),
        "p95_ms": _p95([int(r["elapsed_ms"]) for r in counted]),
    }  # type: Dict[str, Any]
    if arm == "cascade":
        handoffs = {}  # type: Dict[str, int]
        for r in counted:
            if r["handoff_reason"]:
                handoffs[r["handoff_reason"]] = handoffs.get(r["handoff_reason"], 0) + 1
        dark = sum(int(r["darkbloom_microusd"]) for r in counted)
        out["handoffs"] = handoffs
        out["darkbloom_share"] = (dark / total) if total else 0.0
    return out


def _arms(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    present = [a for a in ARMS if any(r["arm"] == a for r in rows)]
    return {a: _arm(rows, a) for a in present}


def _per_task(rows: List[Dict[str, Any]], arm: str) -> Dict[str, List[int]]:
    """task id -> [total cost, run count] over the arm's counted runs."""
    out = {}  # type: Dict[str, List[int]]
    for r in rows:
        if r["arm"] != arm or r["infra"]:
            continue
        slot = out.setdefault(r["task_id"], [0, 0])
        slot[0] += _cost(r)
        slot[1] += 1
    return out


def _ratio(x: Dict[str, List[int]], c: Dict[str, List[int]], sample: List[str]) -> Optional[Fraction]:
    xs = xn = cs = cn = 0
    for t in sample:
        if t in x:
            xs += x[t][0]
            xn += x[t][1]
        if t in c:
            cs += c[t][0]
            cn += c[t][1]
    if xn == 0 or cn == 0 or cs == 0:
        return None
    return Fraction(xs, xn) / Fraction(cs, cn)


def _interval(rows: List[Dict[str, Any]], arm: str, bootstrap: int, seed: int) -> Optional[Dict[str, float]]:
    x, c = _per_task(rows, arm), _per_task(rows, "c")
    tasks = sorted(set(x) | set(c))
    point = _ratio(x, c, tasks)
    if point is None:
        return None
    rng = random.Random(seed)
    draws = []  # type: List[Fraction]
    for _ in range(bootstrap):
        sample = [tasks[rng.randrange(len(tasks))] for _ in tasks]
        value = _ratio(x, c, sample)
        if value is not None:
            draws.append(value)
    draws.sort()
    if draws:
        low = float(draws[int(0.025 * len(draws))])
        high = float(draws[min(len(draws) - 1, int(0.975 * len(draws)))])
    else:
        low = high = float(point)
    return {"ratio": float(point), "low": low, "high": high}


def _recommend(arms: Dict[str, Any], ratios: Dict[str, Any]) -> Dict[str, Any]:
    cas, c = arms.get("cascade"), arms.get("c")
    cc = ratios.get("cascade_to_c")
    if not cas or not c or not cas["runs"] or not c["runs"] or cc is None:
        return {"recommend": False, "failed": ["insufficient_data"]}
    failed = []
    cas_mean = Fraction(cas["mean_cost_microusd"])
    if not (cas_mean * 5 <= Fraction(c["mean_cost_microusd"]) * 4):
        failed.append(COST_CONDITION)
    if not cc["high"] < 1.0:
        failed.append(INTERVAL_CONDITION)
    # c's rate minus cascade's rate, at most five points, on integers
    if (c["passed"] * cas["runs"] - cas["passed"] * c["runs"]) * 100 > 5 * c["runs"] * cas["runs"]:
        failed.append(PASS_CONDITION)
    return {"recommend": not failed, "failed": failed}


def build(rows: List[Dict[str, Any]], bootstrap: int = 10000, seed: int = 0) -> Dict[str, Any]:
    main = [r for r in rows if r["phase"] == "main"]
    pilot = [r for r in rows if r["phase"] == "pilot"]
    arms = _arms(main)
    ratios = {}  # type: Dict[str, Any]
    for key, arm in (("cascade_to_c", "cascade"), ("d_to_c", "d")):
        ratios[key] = _interval(main, arm, bootstrap, seed)
    return {
        "main": {"arms": arms, "ratios": ratios},
        "pilot": {"arms": _arms(pilot)},
        "recommendation": _recommend(arms, ratios),
    }


# ---------------------------------------------------------------------- render

_CONDITION_TEXT = {
    COST_CONDITION: "cascade mean cost is above 80 percent of Claude-only",
    INTERVAL_CONDITION: "the cost ratio interval reaches 1.00 or more",
    PASS_CONDITION: "cascade pass rate is more than five points below Claude-only",
    "insufficient_data": "the cascade or Claude-only arm has no counted runs",
}
_NAMES = {"d": "Darkbloom only (d)", "cascade": "Cascade", "c": "Claude only (c)"}


def _usd(micro: Any) -> str:
    if micro is None:
        return "n/a"
    return "$%d.%06d" % divmod(int(micro), 1000000)


def _ms(value: Any) -> str:
    return "n/a" if value is None else "%.1f" % (value / 1000.0)


def _table(arms: Dict[str, Any]) -> List[str]:
    lines = ["| arm | runs | tests passed | rate | tests edited | infra | mean cost | cost per pass "
             "| median s | p95 s |", "|---|---|---|---|---|---|---|---|---|---|"]
    for name, a in arms.items():
        lines.append("| %s | %d | %d | %.1f%% | %d | %d | %s | %s | %s | %s |" % (
            _NAMES[name], a["runs"], a["passed"], 100 * a["pass_rate"], a["tests_edited"], a["infra"],
            _usd(a["mean_cost_microusd"]), _usd(a["cost_per_passed_microusd"]),
            _ms(a["median_ms"]), _ms(a["p95_ms"])))
    return lines


def render(report: Dict[str, Any]) -> str:
    out = ["# Experiment 3: tests passed is the only judge, from each task's own test files", ""]
    main = report["main"]
    out.append("## Main run")
    out.append("")
    if main["arms"]:
        out += _table(main["arms"])
    else:
        out.append("No main-run rows.")
    cas = main["arms"].get("cascade")
    if cas:
        out.append("")
        reasons = ", ".join("%s %d" % kv for kv in sorted(cas["handoffs"].items())) or "none"
        out.append("Cascade handoffs by reason: %s. Darkbloom share of dollars: %.1f%%."
                   % (reasons, 100 * cas["darkbloom_share"]))
    out.append("")
    out.append("## Cost ratios, 95 percent interval resampled by task")
    out.append("")
    for key, label in (("cascade_to_c", "Cascade to Claude-only"), ("d_to_c", "Darkbloom-only to Claude-only")):
        r = main["ratios"].get(key)
        out.append("- %s: %s" % (label, "n/a" if r is None else "%.3f (%.3f to %.3f)"
                                 % (r["ratio"], r["low"], r["high"])))
    rec = report["recommendation"]
    out.append("")
    out.append("## Recommendation")
    out.append("")
    if rec["recommend"]:
        out.append("Recommend: yes. All three conditions hold: cascade mean cost at most 80 percent of "
                   "Claude-only, ratio interval upper bound below 1.00, pass rate within five points.")
    else:
        out.append("Recommend: no. Failed: " + "; ".join(
            "%s (%s)" % (n, _CONDITION_TEXT.get(n, n)) for n in rec["failed"]) + ".")
    pilot = report["pilot"]["arms"]
    if pilot:
        out += ["", "## Pilot (reported separately, never mixed into the main figures)", ""]
        out += _table(pilot)
    return "\n".join(out) + "\n"


def main_cli(argv: List[str]) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="evaluation.report")
    parser.add_argument("--results", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    with open(args.results) as fh:
        rows = [json.loads(line) for line in fh if line.strip()]
    text = render(build(rows))
    with open(args.out, "w") as fh:
        fh.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main_cli(sys.argv[1:]))
