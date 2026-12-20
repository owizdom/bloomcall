"""Experiment 3 report: evaluation.report.build and render (contract: EXP3-CONTRACT.md, section Report).

Rows are result rows as run_one produces them. The contract does not fix the shape of build()'s result,
so these tests pin this one (flagged in the track report):

  report["main"]["arms"][arm]  = {"runs", "passed", "pass_rate", "tests_edited", "infra",
                                  "mean_cost_microusd", "cost_per_passed_microusd", "median_ms", "p95_ms"}
      'runs' excludes infrastructure failures; 'infra' counts them. Cost of a run is
      darkbloom_microusd + claude_microusd + unknown_microusd. A run is passed when tests_passed is true and
      tests_edited is false. p95 is the nearest-rank percentile (fixtures avoid the cases where methods differ).
  report["main"]["arms"]["cascade"] also has {"handoffs": {reason: count}, "darkbloom_share": float}
  report["main"]["ratios"]["cascade_to_c" | "d_to_c"] = {"ratio", "low", "high"}   (ratio of mean costs)
  report["pilot"]["arms"][arm]     same per-arm shape, from phase == "pilot" rows only
  report["recommendation"]         = {"recommend": bool, "failed": [condition names]} with the names
      "cost_80_percent", "interval_upper_bound", "pass_rate_within_five_points"
"""
import importlib
import importlib.util
import re
from pathlib import Path

import pytest

FIX = Path(__file__).resolve().parent / "fixtures" / "exp3"
_spec = importlib.util.spec_from_file_location("bloomcall_test_exp3_builders_r", str(FIX / "builders.py"))
B = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(B)


def R():
    return importlib.import_module("evaluation.report")


def row(task, arm, rep=0, phase="main", passed=True, d=0, c=0, unknown=0, ms=1000, d_ms=0, c_ms=0,
        reason=None, edited=False, infra=False, exit_code=None, result=None):
    if exit_code is None:
        exit_code = 3 if infra else 0
    return {
        "id": "%s__%s__%s__%d" % (phase, task, arm, rep), "phase": phase, "task_id": task, "arm": arm,
        "rep": rep, "result": result or ("resolved" if passed else "unresolved"),
        "tests_passed": passed, "winner": None,
        "handoff_reason": reason, "darkbloom_microusd": d, "claude_microusd": c, "unknown_microusd": unknown,
        "elapsed_ms": ms, "darkbloom_ms": d_ms, "claude_ms": c_ms, "patch_sha256": None,
        "source_files_changed": 0, "tests_edited": edited, "infra": infra, "exit_code": exit_code,
    }


def fixture_rows():
    rows = []
    # arm c: 5 runs, 4 passed; costs 1000..5000; wall times with a tied top pair
    for i, (p, cost, ms) in enumerate([(True, 1000, 1000), (True, 2000, 2000), (True, 3000, 3000),
                                       (True, 4000, 9000), (False, 5000, 9000)], 1):
        rows.append(row("t%d" % i, "c", passed=p, c=cost, ms=ms, c_ms=ms))
    # arm d: 5 counted runs (one passes but edited a test, one fails), plus one infrastructure failure
    for i, (p, cost, ms, ed) in enumerate([(True, 100, 100, False), (True, 200, 200, False),
                                           (False, 300, 300, False), (True, 400, 500, True),
                                           (True, 500, 500, False)], 1):
        rows.append(row("t%d" % i, "d", passed=p, d=cost, ms=ms, d_ms=ms, edited=ed))
    rows.append(row("t6", "d", passed=False, d=777, ms=50, infra=True))
    # arm cascade: 5 runs, 4 passed; Darkbloom 100 each, Claude 0/900/600/1000/500
    for i, (p, cc, reason, ms) in enumerate([(True, 0, None, 500), (True, 900, "tests_failed", 1000),
                                             (True, 600, "agent_error", 1500), (True, 1000, "tests_failed", 2000),
                                             (False, 500, "tests_failed", 2000)], 1):
        rows.append(row("t%d" % i, "cascade", passed=p, d=100, c=cc, ms=ms, reason=reason))
    return rows


def arms(rep):
    return rep["main"]["arms"]


def test_counts_rates_costs_and_wall_time_for_claude_only():
    a = arms(R().build(fixture_rows(), bootstrap=200, seed=0))["c"]
    assert a["runs"] == 5 and a["passed"] == 4 and a["pass_rate"] == pytest.approx(0.8)
    assert a["tests_edited"] == 0 and a["infra"] == 0
    assert a["mean_cost_microusd"] == 3000
    assert a["cost_per_passed_microusd"] == 3750
    assert a["median_ms"] == 3000 and a["p95_ms"] == 9000


def test_darkbloom_only_counts_edited_tests_as_not_passed_and_excludes_infra_from_rates():
    a = arms(R().build(fixture_rows(), bootstrap=200, seed=0))["d"]
    assert a["runs"] == 5 and a["infra"] == 1
    assert a["tests_edited"] == 1
    assert a["passed"] == 3 and a["pass_rate"] == pytest.approx(0.6)
    assert a["mean_cost_microusd"] == 300  # (100+200+300+400+500)/5; the 777 infrastructure run is excluded
    assert a["cost_per_passed_microusd"] == 500
    assert a["median_ms"] == 300 and a["p95_ms"] == 500


def test_cascade_handoffs_by_reason_and_darkbloom_share_of_dollars():
    a = arms(R().build(fixture_rows(), bootstrap=200, seed=0))["cascade"]
    assert a["runs"] == 5 and a["passed"] == 4
    assert a["handoffs"] == {"tests_failed": 3, "agent_error": 1}
    assert a["mean_cost_microusd"] == 700 and a["cost_per_passed_microusd"] == 875
    assert a["darkbloom_share"] == pytest.approx(500 / 3500)
    assert a["median_ms"] == 1500 and a["p95_ms"] == 2000


def test_cost_ratios_point_estimates_with_an_interval_around_them():
    ratios = R().build(fixture_rows(), bootstrap=500, seed=0)["main"]["ratios"]
    cc, dc = ratios["cascade_to_c"], ratios["d_to_c"]
    assert cc["ratio"] == pytest.approx(700 / 3000) and dc["ratio"] == pytest.approx(300 / 3000)
    for r in (cc, dc):
        assert r["low"] <= r["ratio"] <= r["high"]


def test_build_is_deterministic_for_a_seed():
    a = R().build(fixture_rows(), bootstrap=300, seed=5)
    b = R().build(fixture_rows(), bootstrap=300, seed=5)
    assert a == b


def test_money_is_summed_as_integers_not_floats():
    big = 10 ** 17 + 1  # a float cannot hold this exactly
    rows = [row("t1", "c", c=big), row("t2", "c", c=big)]
    a = arms(R().build(rows, bootstrap=10, seed=0))["c"]
    assert a["mean_cost_microusd"] == big and a["cost_per_passed_microusd"] == big
    assert isinstance(a["mean_cost_microusd"], int)


# ------------------------------------------------------------------- bootstrap


def test_bootstrap_resamples_by_task_not_by_run():
    # 2 tasks x 20 reps. Per-task cost is constant, so task A has ratio 1.0 and task B ratio 0.2.
    # Resampling tasks gives overall ratios of 0.2, 0.4 or 1.0, a wide interval. Resampling runs would
    # give about 0.4 plus or minus a few hundredths.
    rows = []
    for rep in range(20):
        rows.append(row("A", "c", rep, c=1000))
        rows.append(row("B", "c", rep, c=3000))
        rows.append(row("A", "cascade", rep, d=500, c=500))
        rows.append(row("B", "cascade", rep, d=300, c=300))
        rows.append(row("A", "d", rep, d=1000))
        rows.append(row("B", "d", rep, d=3000))
    r = R().build(rows, bootstrap=2000, seed=0)["main"]["ratios"]["cascade_to_c"]
    assert r["ratio"] == pytest.approx(1600 / 4000)
    assert r["high"] - r["low"] > 0.5
    assert r["low"] == pytest.approx(0.2, abs=0.05) and r["high"] == pytest.approx(1.0, abs=0.05)


# -------------------------------------------------------------- recommendation


def tasks_rows(n, c_cost, cascade_costs, c_pass=None, cascade_pass=None):
    rows = []
    for i in range(n):
        t = "t%d" % i
        rows.append(row(t, "c", c=c_cost, passed=True if c_pass is None else c_pass[i]))
        rows.append(row(t, "cascade", c=cascade_costs[i],
                        passed=True if cascade_pass is None else cascade_pass[i]))
        rows.append(row(t, "d", d=10))
    return rows


def rec(rows):
    return R().build(rows, bootstrap=1000, seed=0)["recommendation"]


def test_recommend_is_true_when_all_three_conditions_hold():
    r = rec(tasks_rows(5, 1000, [500] * 5))
    assert r["recommend"] is True and r["failed"] == []


def test_recommend_is_false_naming_the_cost_condition():
    r = rec(tasks_rows(5, 1000, [900] * 5))  # ratio 0.9: interval below 1.00, pass rates equal
    assert r["recommend"] is False and r["failed"] == ["cost_80_percent"]


def test_recommend_is_false_naming_the_interval_upper_bound():
    # mean ratio 0.75 but the task-level interval reaches above 1.00
    r = rec(tasks_rows(4, 1000, [0, 0, 0, 3000]))
    assert r["recommend"] is False and r["failed"] == ["interval_upper_bound"]


def test_recommend_is_false_naming_the_pass_rate():
    r = rec(tasks_rows(5, 1000, [500] * 5, cascade_pass=[True, True, True, False, False]))
    assert r["recommend"] is False and r["failed"] == ["pass_rate_within_five_points"]


def test_pass_rate_exactly_five_points_below_claude_is_still_within():
    n = 20
    r = rec(tasks_rows(n, 1000, [500] * n, cascade_pass=[True] * 19 + [False]))
    assert r["recommend"] is True and r["failed"] == []


def test_pass_rate_just_over_five_points_below_claude_fails():
    n = 19
    r = rec(tasks_rows(n, 1000, [500] * n, cascade_pass=[True] * 17 + [False] * 2))  # 10.5 points
    assert r["recommend"] is False and r["failed"] == ["pass_rate_within_five_points"]


def test_recommend_names_every_failing_condition():
    r = rec(tasks_rows(5, 1000, [900] * 5, cascade_pass=[True, True, False, False, False]))
    assert r["recommend"] is False
    assert sorted(r["failed"]) == ["cost_80_percent", "pass_rate_within_five_points"]


# ----------------------------------------------------------------------- pilot


def test_pilot_rows_never_enter_main_figures_and_are_reported_separately():
    base = fixture_rows()
    pilot = [row("p1", "c", phase="pilot", c=99999, passed=False, ms=77777),
             row("p1", "d", phase="pilot", d=88888, ms=1),
             row("p1", "cascade", phase="pilot", d=5, c=5, ms=2)]
    plain = R().build(base, bootstrap=200, seed=0)
    mixed = R().build(base + pilot, bootstrap=200, seed=0)
    assert mixed["main"] == plain["main"]
    assert mixed["recommendation"] == plain["recommendation"]
    p = mixed["pilot"]["arms"]
    assert p["c"]["runs"] == 1 and p["c"]["passed"] == 0 and p["c"]["mean_cost_microusd"] == 99999
    assert p["d"]["mean_cost_microusd"] == 88888 and p["cascade"]["runs"] == 1


# ---------------------------------------------------------------------- render


def test_render_first_line_says_the_judge_is_tests_passed():
    text = R().render(R().build(fixture_rows(), bootstrap=200, seed=0))
    first = text.splitlines()[0]
    assert "tests passed" in first.lower()
    assert not re.search(r"\bsolved\b", text.lower())


def test_render_states_the_recommendation_outcome():
    good = R().render(R().build(tasks_rows(5, 1000, [500] * 5), bootstrap=200, seed=0))
    bad = R().render(R().build(tasks_rows(5, 1000, [900] * 5), bootstrap=200, seed=0))
    assert "recommend" in good.lower() and "recommend" in bad.lower()
    assert good != bad
    assert "cost_80_percent" in bad or "80 percent" in bad.lower() or "80%" in bad
