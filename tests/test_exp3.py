"""Experiment 3 harness: tasks, runs, plan execution, CLI (contract: EXP3-CONTRACT.md).

evaluation.exp3 is imported lazily so a missing package fails each test on its own. Throwaway git
repositories are built in tmp_path through tests/fixtures/exp3/builders.py. No network, no real tool.

Signatures these tests rely on (the contract leaves some open; each is flagged in the track report):
  candidates(repo: Path, since: str) -> list[dict]
  prepare(repo: Path, candidate: dict, work_dir: Path, test_command_template: str) -> dict
      (template is the 4th positional argument; the task record also lets validate find its repository)
  validate(task: dict, run_test) -> dict
  run_one(task, arm, rep, phase, tool, budget_microusd, limits) -> dict
  run_plan(tasks, arms, reps, phase, seed) -> list[(task, arm, rep)]
  execute_plan(plan, results_path, tool, ceilings, per_run_budget_microusd, limits,
               phase=..., prior_spend=None, max_infra=None) -> dict
  The record the tool returns carries 'patch_text' (str) and 'patch_paths' (list), see builders.make_record.
"""
import hashlib
import importlib
import importlib.util
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

FIX = Path(__file__).resolve().parent / "fixtures" / "exp3"
_spec = importlib.util.spec_from_file_location("bloomcall_test_exp3_builders", str(FIX / "builders.py"))
B = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(B)
G = B.G

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = "python3 -m pytest -q {tests}"
LIMITS = {"turns": 10, "seconds": 60}


def E():
    return importlib.import_module("evaluation.exp3")


@pytest.fixture
def src(tmp_path):
    repo = tmp_path / "srcrepo"
    shas = B.build_source_repo(repo)
    return repo, shas


def by_commit(cands):
    return {c["commit"]: c for c in cands}


# ------------------------------------------------------------------ candidates


def test_candidates_are_the_eligible_commits_after_since_oldest_first(src):
    repo, s = src
    cands = E().candidates(repo, "2026-11-05")
    assert [c["commit"] for c in cands] == [s["A"], s["F"], s["G"]]


def test_candidates_since_far_past_adds_the_early_commit_and_never_the_root(src):
    repo, s = src
    cands = E().candidates(repo, "2000-01-01")
    assert [c["commit"] for c in cands] == [s["early"], s["A"], s["F"], s["G"]]
    assert s["base"] not in [c["commit"] for c in cands]


@pytest.mark.parametrize("key", ["B", "C", "D", "M", "side", "base"])
def test_ineligible_commits_never_appear(src, key):
    repo, s = src
    got = [c["commit"] for c in E().candidates(repo, "2000-01-01")]
    assert s[key] not in got  # B test-only, C source-only, D no .py source, M merge, side test-only, base root


def test_candidate_has_exactly_the_listed_fields_and_split_paths(src):
    repo, s = src
    c = by_commit(E().candidates(repo, "2026-11-05"))
    a = c[s["A"]]
    assert sorted(a) == ["commit", "parent", "source_paths", "subject_sha256", "test_paths"]
    assert a["parent"] == G.out(repo, "rev-parse", s["A"] + "^")
    assert sorted(a["test_paths"]) == ["tests/test_calc.py"]
    assert sorted(a["source_paths"]) == ["src/calc.py"]
    assert sorted(c[s["F"]]["test_paths"]) == ["tests/my tests/test_mul.py"]
    assert sorted(c[s["G"]]["test_paths"]) == ["pkg/util_test.py"]
    assert sorted(c[s["G"]]["source_paths"]) == ["pkg/util.py"]


def test_subject_is_stored_only_as_a_sha256_and_never_as_text(src):
    repo, s = src
    cands = E().candidates(repo, "2000-01-01")
    text = json.dumps(cands)
    for key, subject in B.SUBJECTS.items():
        assert subject not in text
    for word in ("SECRETWORD", "frobsubject", "gizmosubject", "alpha"):
        assert word not in text
    a = by_commit(cands)[s["A"]]
    assert a["subject_sha256"] == hashlib.sha256(B.SUBJECTS["A"].encode("utf-8")).hexdigest()


def test_candidates_leave_the_source_repository_byte_identical(src):
    repo, _ = src
    before = G.dir_state(repo)
    E().candidates(repo, "2000-01-01")
    assert G.dir_state(repo) == before


# --------------------------------------------------------------------- prepare


def tree_map(repo, rev):
    raw = G.git(repo, "ls-tree", "-r", "-z", rev).stdout.decode()
    out = {}
    for entry in raw.split("\0"):
        if entry:
            meta, path = entry.split("\t", 1)
            out[path] = meta
    return out


def prep(repo, shas, key, work):
    cand = by_commit(E().candidates(repo, "2000-01-01"))[shas[key]]
    return cand, E().prepare(repo, cand, work, TEMPLATE)


def test_prepare_builds_one_commit_of_parent_tree_plus_the_commits_test_files(src, tmp_path):
    repo, s = src
    work = tmp_path / "work"
    cand, task = prep(repo, s, "A", work)
    task_repo = work / "tasks" / ("srcrepo-" + s["A"][:12]) / "repo"
    assert task["task_id"] == "srcrepo-" + s["A"][:12]
    assert task_repo.is_dir()
    assert G.out(task_repo, "rev-list", "--count", "HEAD") == "1"
    assert G.out(task_repo, "rev-parse", "HEAD") == task["base"]
    expected = tree_map(repo, cand["parent"])
    expected["tests/test_calc.py"] = tree_map(repo, s["A"])["tests/test_calc.py"]
    assert tree_map(task_repo, "HEAD") == expected
    # the base is red material: parent's source, the commit's tests
    assert (task_repo / "src" / "calc.py").read_text() == B.CALC_EARLY
    assert (task_repo / "tests" / "test_calc.py").is_file()
    assert G.out(task_repo, "status", "--porcelain") == ""


def test_prepare_task_record_fields(src, tmp_path):
    repo, s = src
    cand, task = prep(repo, s, "A", tmp_path / "work")
    for key in ("task_id", "source_repo", "commit", "parent", "base", "test_paths", "source_paths",
                "instruction", "test_command"):
        assert key in task
    assert task["commit"] == s["A"] and task["parent"] == cand["parent"]
    assert Path(task["source_repo"]).resolve() == Path(repo).resolve()
    assert task["test_paths"] == cand["test_paths"] and task["source_paths"] == cand["source_paths"]
    assert task["base"] != task["parent"] and len(task["base"]) == 40


def test_prepare_instruction_is_exact(src, tmp_path):
    repo, s = src
    cand, task = prep(repo, s, "A", tmp_path / "work")
    assert task["instruction"] == "Make the failing tests pass: tests/test_calc.py. Do not edit the tests."


def test_prepare_instruction_joins_paths_with_comma_space(tmp_path):
    repo = tmp_path / "multi"
    G.make_repo(repo, {"src/m.py": "X = 1\n", "tests/test_x.py": "def test_x():\n    assert True\n"})
    G.write_files(repo, {"src/m.py": "X = 2\n", "tests/test_a.py": "def test_a():\n    assert True\n",
                         "tests/test_b.py": "def test_b():\n    assert True\n"})
    G.git(repo, "add", "-A")
    G.git(repo, "commit", "-q", "-m", "two tests", env={"GIT_AUTHOR_DATE": "2026-11-10T12:00:00+00:00",
                                                         "GIT_COMMITTER_DATE": "2026-11-10T12:00:00+00:00"})
    cand = E().candidates(repo, "2026-11-01")[0]
    task = E().prepare(repo, cand, tmp_path / "work", TEMPLATE)
    assert task["instruction"] == ("Make the failing tests pass: " + ", ".join(cand["test_paths"])
                                   + ". Do not edit the tests.")
    assert sorted(cand["test_paths"]) == ["tests/test_a.py", "tests/test_b.py"]


def test_prepare_test_command_shell_quotes_paths_with_spaces(src, tmp_path):
    repo, s = src
    cand, task = prep(repo, s, "F", tmp_path / "work")
    quoted = " ".join(shlex.quote(p) for p in cand["test_paths"])
    assert task["test_command"] == TEMPLATE.replace("{tests}", quoted)
    assert shlex.split(task["test_command"]) == ["python3", "-m", "pytest", "-q"] + cand["test_paths"]
    assert "{tests}" not in task["test_command"]
    assert "'tests/my tests/test_mul.py'" in task["test_command"]
    task_repo = tmp_path / "work" / "tasks" / task["task_id"] / "repo"
    assert (task_repo / "tests" / "my tests" / "test_mul.py").is_file()


def test_prepare_leaves_the_source_repository_byte_identical(src, tmp_path):
    repo, s = src
    cands = E().candidates(repo, "2000-01-01")
    before = G.dir_state(repo)
    for cand in cands:
        E().prepare(repo, cand, tmp_path / "work", TEMPLATE)
    assert G.dir_state(repo) == before


def test_prepare_writes_nothing_outside_the_work_dir(src, tmp_path):
    repo, s = src
    cand, task = prep(repo, s, "G", tmp_path / "work")
    assert (tmp_path / "work" / "tasks" / task["task_id"] / "repo").is_dir()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["srcrepo", "work"]
    assert G.out(repo, "status", "--porcelain") == ""


# -------------------------------------------------------------------- validate


class FakeRunTest:
    """Decides green/red from the content of src/calc.py in the cwd; or follows a scripted list."""

    def __init__(self, script=None, expect_calc=None):
        self.script = list(script) if script else None
        self.expect_calc = expect_calc
        self.calls = []

    def __call__(self, command, cwd):
        cwd = Path(cwd)
        assert cwd.is_dir()
        calc = cwd / "src" / "calc.py"
        self.calls.append({"command": command, "cwd": str(cwd),
                           "calc": calc.read_text() if calc.exists() else None})
        if self.script is not None:
            status = self.script.pop(0)
            return (status, {"passed": 0, "failed": 1, "timeout": 124, "error": 2}[status])
        if calc.read_text() == self.expect_calc:
            return ("passed", 0)
        return ("failed", 1)


def prepared_A(src, tmp_path):
    repo, s = src
    return prep(repo, s, "A", tmp_path / "work")[1]


def test_validate_accepts_red_base_then_green_reference(src, tmp_path):
    task = prepared_A(src, tmp_path)
    rt = FakeRunTest(expect_calc=B.CALC_A)
    res = E().validate(task, rt)
    assert res["task_id"] == task["task_id"]
    assert res["base"] == "failed" and res["reference"] == "passed"
    assert res["valid"] is True and isinstance(res["why"], str)
    assert len(rt.calls) == 2
    assert rt.calls[0]["calc"] == B.CALC_EARLY  # base: the parent's source
    assert rt.calls[1]["calc"] == B.CALC_A      # reference: the commit's source overlaid
    assert all(c["command"] == task["test_command"] for c in rt.calls)


def test_validate_result_has_exactly_the_listed_fields(src, tmp_path):
    task = prepared_A(src, tmp_path)
    res = E().validate(task, FakeRunTest(expect_calc=B.CALC_A))
    assert sorted(res) == ["base", "reference", "task_id", "valid", "why"]


def test_validate_leaves_the_source_repository_byte_identical(src, tmp_path):
    repo, _ = src
    task = prepared_A(src, tmp_path)
    before = G.dir_state(repo)
    E().validate(task, FakeRunTest(expect_calc=B.CALC_A))
    assert G.dir_state(repo) == before


def test_validate_rejects_a_green_base(src, tmp_path):
    res = E().validate(prepared_A(src, tmp_path), FakeRunTest(script=["passed", "passed"]))
    assert res["valid"] is False and res["base"] == "passed"
    assert isinstance(res["why"], str) and res["why"].strip()


def test_validate_rejects_a_base_timeout(src, tmp_path):
    res = E().validate(prepared_A(src, tmp_path), FakeRunTest(script=["timeout", "passed"]))
    assert res["valid"] is False and res["base"] == "timeout"
    assert res["why"].strip()


def test_validate_rejects_a_base_error(src, tmp_path):
    res = E().validate(prepared_A(src, tmp_path), FakeRunTest(script=["error", "passed"]))
    assert res["valid"] is False and res["base"] == "error"
    assert res["why"].strip()


@pytest.mark.parametrize("ref", ["failed", "timeout", "error"])
def test_validate_rejects_a_reference_that_is_not_green(src, tmp_path, ref):
    res = E().validate(prepared_A(src, tmp_path), FakeRunTest(script=["failed", ref]))
    assert res["valid"] is False and res["base"] == "failed" and res["reference"] == ref
    assert res["why"].strip()


def test_validate_reasons_differ_between_failure_kinds(src, tmp_path):
    whys = set()
    for script in (["passed", "passed"], ["timeout", "passed"], ["error", "passed"], ["failed", "failed"]):
        task = prepared_A(src, tmp_path / ("t%d" % len(whys)))
        whys.add(E().validate(task, FakeRunTest(script=script))["why"])
    assert len(whys) == 4


# ----------------------------------------------------------------------- runs


def task_of(tid="t1", tests=("tests/test_a.py",)):
    return {"task_id": tid, "test_paths": list(tests), "source_paths": ["src/a.py"]}


def test_run_one_returns_exactly_the_listed_fields_with_values():
    rec = B.make_record(result="resolved", winner="claude", reason="tests_failed", d_known=120, c_known=900,
                        c_unknown=30, elapsed_ms=12000, d_ms=4000, c_ms=7000,
                        paths=("src/a.py", "src/b.py"), source_files=2)
    tool = B.FakeTool(lambda *a: rec)
    row = E().run_one(task_of(), "cascade", 1, "pilot", tool, 777, LIMITS)
    assert sorted(row) == sorted(B.FIELDS)
    assert tool.calls == [("t1", "cascade", 777, LIMITS)]
    assert row["id"] == "pilot__t1__cascade__1"
    assert (row["phase"], row["task_id"], row["arm"], row["rep"]) == ("pilot", "t1", "cascade", 1)
    assert row["result"] == "resolved" and row["tests_passed"] is True
    assert row["winner"] == "claude" and row["handoff_reason"] == "tests_failed"
    assert row["darkbloom_microusd"] == 120 and row["claude_microusd"] == 900 and row["unknown_microusd"] == 30
    assert row["elapsed_ms"] == 12000 and row["darkbloom_ms"] == 4000 and row["claude_ms"] == 7000
    assert row["patch_sha256"] == rec["patch"]["sha256"]
    assert row["source_files_changed"] == 2
    assert row["tests_edited"] is False and row["infra"] is False and row["exit_code"] == 0


def test_run_one_without_a_patch():
    rec = B.make_record(result="unresolved", winner=None, exit_code=1, d_known=50, d_ms=3000)
    row = E().run_one(task_of(), "d", 0, "main", B.FakeTool(lambda *a: rec), 100, LIMITS)
    assert row["tests_passed"] is False and row["winner"] is None
    assert row["patch_sha256"] is None and row["source_files_changed"] == 0
    assert row["infra"] is False and row["exit_code"] == 1


def test_run_one_detects_a_patch_that_edits_a_test_and_does_not_count_it_as_passed():
    rec = B.make_record(result="resolved", winner="darkbloom", paths=("src/a.py", "tests/test_a.py"))
    row = E().run_one(task_of(), "d", 0, "main", B.FakeTool(lambda *a: rec), 100, LIMITS)
    assert row["result"] == "resolved"
    assert row["tests_edited"] is True
    assert row["tests_passed"] is False


def test_run_one_edit_of_another_test_file_is_not_an_edit_of_the_tasks_tests():
    rec = B.make_record(result="resolved", winner="darkbloom", paths=("src/a.py", "tests/test_other.py"))
    row = E().run_one(task_of(), "d", 0, "main", B.FakeTool(lambda *a: rec), 100, LIMITS)
    assert row["tests_edited"] is False and row["tests_passed"] is True


@pytest.mark.parametrize("code,infra", [(3, True), (4, True), (0, False), (1, False), (2, False)])
def test_run_one_infra_is_true_for_exit_codes_3_and_4(code, infra):
    rec = B.make_record(result="error", winner=None, exit_code=code)
    row = E().run_one(task_of(), "c", 0, "main", B.FakeTool(lambda *a: rec), 100, LIMITS)
    assert row["infra"] is infra and row["exit_code"] == code


def test_run_one_a_cancelled_run_is_infra():
    rec = B.make_record(result="cancelled", winner=None, exit_code=130)
    row = E().run_one(task_of(), "c", 0, "main", B.FakeTool(lambda *a: rec), 100, LIMITS)
    assert row["infra"] is True and row["tests_passed"] is False


# ------------------------------------------------------------------- run_plan


def tasks3():
    return [task_of("t1"), task_of("t2"), task_of("t3")]


def plan_ids(plan):
    return [(t["task_id"], arm, rep) for t, arm, rep in plan]


def test_run_plan_is_every_combination_exactly_once():
    plan = E().run_plan(tasks3(), ["d", "cascade", "c"], 2, "main", 7)
    ids = plan_ids(plan)
    assert len(ids) == 18 and len(set(ids)) == 18
    for t in ("t1", "t2", "t3"):
        for arm in ("d", "cascade", "c"):
            assert len([i for i in ids if i[0] == t and i[1] == arm]) == 2
    assert all(len(item) == 3 for item in plan)


def test_run_plan_is_deterministic_for_a_seed_and_differs_for_another():
    a = plan_ids(E().run_plan(tasks3(), ["d", "cascade", "c"], 2, "main", 7))
    b = plan_ids(E().run_plan(tasks3(), ["d", "cascade", "c"], 2, "main", 7))
    assert a == b
    others = [plan_ids(E().run_plan(tasks3(), ["d", "cascade", "c"], 2, "main", s)) for s in (1, 2, 3, 4, 5)]
    assert any(o != a for o in others)
    assert sorted(a) == sorted(others[0])


def test_run_plan_is_shuffled_not_left_in_input_order():
    ids = plan_ids(E().run_plan(tasks3(), ["d", "cascade", "c"], 2, "main", 7))
    assert ids != sorted(ids)


# --------------------------------------------------------------- execute_plan

BIG = {"anthropic_microusd": 10 ** 9, "darkbloom_microusd": 10 ** 9}


def items(spec):
    """spec: list of (task id, arm, rep)."""
    return [(task_of(t), arm, rep) for t, arm, rep in spec]


def read_rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def go(plan, path, tool, ceilings=None, budget=400000, phase="pilot", **kw):
    return E().execute_plan(plan, path, tool, ceilings or BIG, budget, LIMITS, phase=phase, **kw)


def test_execute_plan_appends_one_flushed_json_line_per_run(tmp_path):
    path = tmp_path / "r.jsonl"
    seen = []

    def fn(task, arm, budget, limits):
        seen.append(len(read_rows(path)) if path.exists() else 0)
        return B.default_record(arm)

    res = go(items([("t1", "d", 0), ("t1", "c", 0), ("t2", "cascade", 0)]), path, B.FakeTool(fn))
    assert seen == [0, 1, 2]  # each finished run was on disk before the next one started
    rows = read_rows(path)
    assert [r["id"] for r in rows] == ["pilot__t1__d__0", "pilot__t1__c__0", "pilot__t2__cascade__0"]
    assert all(sorted(r) == sorted(B.FIELDS) for r in rows)
    assert res["ran"] == 3 and res["skipped_existing"] == 0 and res["stopped"] is None
    assert sorted(res) == ["anthropic_microusd", "darkbloom_microusd", "ran", "skipped_existing", "stopped"]


def test_execute_plan_resumes_without_rerunning_finished_ids(tmp_path):
    path = tmp_path / "r.jsonl"
    plan = items([("t1", "d", 0), ("t1", "c", 0), ("t2", "d", 0)])
    first = B.FakeTool()
    go(plan[:1], path, first)
    assert len(first.calls) == 1
    second = B.FakeTool()
    res = go(plan, path, second)
    assert [c[:2] for c in second.calls] == [("t1", "c"), ("t2", "d")]
    assert res["ran"] == 2 and res["skipped_existing"] == 1
    assert [r["id"] for r in read_rows(path)] == ["pilot__t1__d__0", "pilot__t1__c__0", "pilot__t2__d__0"]


def test_execute_plan_totals_count_what_is_already_in_the_results_file(tmp_path):
    path = tmp_path / "r.jsonl"
    go(items([("t1", "c", 0)]), path, B.FakeTool(lambda t, a, b, l: B.make_record(
        winner="claude", c_known=300, d_ms=0, c_ms=100)))
    res = go(items([("t1", "c", 0), ("t2", "d", 0)]), path, B.FakeTool(lambda t, a, b, l: B.make_record(
        winner="darkbloom", d_known=40, d_ms=100)))
    assert res["anthropic_microusd"] == 300 and res["darkbloom_microusd"] == 40


def test_anthropic_ceiling_is_a_running_total_and_stops_the_plan(tmp_path):
    path = tmp_path / "r.jsonl"
    tool = B.FakeTool(lambda t, a, b, l: B.make_record(winner="claude", c_known=300000, d_ms=0, c_ms=100))
    plan = items([("t1", "c", 0), ("t2", "c", 0), ("t3", "c", 0), ("t4", "c", 0)])
    res = go(plan, path, tool, ceilings={"anthropic_microusd": 1000000, "darkbloom_microusd": 10 ** 9})
    # remaining 1.0M, then 0.7M, then 0.4M (equal to the per-run budget, still allowed), then 0.1M
    assert res["ran"] == 3 and res["stopped"] == "anthropic_ceiling"
    assert res["anthropic_microusd"] == 900000
    assert len(tool.calls) == 3 and len(read_rows(path)) == 3


def test_anthropic_ceiling_includes_prior_spend(tmp_path):
    tool = B.FakeTool()
    res = go(items([("t1", "c", 0)]), tmp_path / "r.jsonl", tool,
             ceilings={"anthropic_microusd": 1000000, "darkbloom_microusd": 10 ** 9},
             prior_spend={"anthropic_microusd": 700000, "darkbloom_microusd": 0})
    assert tool.calls == [] and res["ran"] == 0 and res["stopped"] == "anthropic_ceiling"
    assert res["anthropic_microusd"] == 700000


def test_unknown_spend_counts_fully_against_the_provider_that_incurred_it(tmp_path):
    # arm c: unknown spend is Anthropic's
    path = tmp_path / "c.jsonl"
    tool = B.FakeTool(lambda t, a, b, l: B.make_record(
        result="error", winner=None, exit_code=3, c_unknown=700000, d_ms=0, c_ms=100))
    res = go(items([("t1", "c", 0), ("t2", "c", 0)]), path, tool,
             ceilings={"anthropic_microusd": 1000000, "darkbloom_microusd": 10 ** 9}, max_infra=10)
    assert res["ran"] == 1 and res["stopped"] == "anthropic_ceiling" and res["anthropic_microusd"] == 700000
    # arm d: unknown spend is Darkbloom's and does not touch the Anthropic total
    path = tmp_path / "d.jsonl"
    tool = B.FakeTool(lambda t, a, b, l: B.make_record(
        result="error", winner=None, exit_code=3, d_unknown=700000, d_ms=100))
    res = go(items([("t1", "d", 0), ("t2", "d", 0)]), path, tool,
             ceilings={"anthropic_microusd": 10 ** 9, "darkbloom_microusd": 1000000}, max_infra=10)
    assert res["ran"] == 1 and res["stopped"] == "darkbloom_ceiling"
    assert res["darkbloom_microusd"] == 700000 and res["anthropic_microusd"] == 0


def test_unknown_spend_already_in_the_results_file_counts_against_the_ceiling(tmp_path):
    path = tmp_path / "r.jsonl"
    prior = E().run_one(task_of("t0"), "c", 0, "pilot", B.FakeTool(lambda *a: B.make_record(
        result="error", winner=None, exit_code=3, c_unknown=800000, d_ms=0, c_ms=1)), 100, LIMITS)
    path.write_text(json.dumps(prior) + "\n")
    tool = B.FakeTool()
    res = go(items([("t1", "c", 0)]), path, tool, ceilings={"anthropic_microusd": 1000000,
                                                            "darkbloom_microusd": 10 ** 9})
    assert tool.calls == [] and res["stopped"] == "anthropic_ceiling" and res["anthropic_microusd"] == 800000


def test_anthropic_ceiling_stops_the_whole_plan_including_darkbloom_only_runs(tmp_path):
    path = tmp_path / "r.jsonl"
    tool = B.FakeTool(lambda t, a, b, l: B.make_record(winner="claude", c_known=300000, d_ms=0, c_ms=100)
                      if a == "c" else B.default_record(a))
    plan = items([("t1", "c", 0), ("t2", "d", 0), ("t3", "d", 0)])
    res = go(plan, path, tool, ceilings={"anthropic_microusd": 500000, "darkbloom_microusd": 10 ** 9})
    assert res["ran"] == 1 and res["stopped"] == "anthropic_ceiling"
    assert [c[1] for c in tool.calls] == ["c"]


def test_anthropic_allowance_too_small_stops_before_a_darkbloom_only_first_run(tmp_path):
    tool = B.FakeTool()
    res = go(items([("t1", "d", 0)]), tmp_path / "r.jsonl", tool,
             ceilings={"anthropic_microusd": 100000, "darkbloom_microusd": 10 ** 9})
    assert tool.calls == [] and res["ran"] == 0 and res["stopped"] == "anthropic_ceiling"


def test_darkbloom_ceiling_is_a_running_total_for_arms_that_use_darkbloom(tmp_path):
    path = tmp_path / "r.jsonl"
    tool = B.FakeTool(lambda t, a, b, l: B.make_record(winner="darkbloom", d_known=200000, d_ms=100))
    plan = items([("t1", "d", 0), ("t2", "d", 0), ("t3", "d", 0)])
    res = go(plan, path, tool, ceilings={"anthropic_microusd": 10 ** 9, "darkbloom_microusd": 500000})
    assert res["ran"] == 1 and res["stopped"] == "darkbloom_ceiling"
    assert res["darkbloom_microusd"] == 200000


def test_darkbloom_ceiling_does_not_apply_to_claude_only_runs(tmp_path):
    tool = B.FakeTool()
    res = go(items([("t1", "c", 0), ("t2", "c", 0)]), tmp_path / "r.jsonl", tool,
             ceilings={"anthropic_microusd": 10 ** 9, "darkbloom_microusd": 0})
    assert res["ran"] == 2 and res["stopped"] is None


def test_the_tool_is_handed_the_per_run_budget_when_the_allowance_covers_it(tmp_path):
    tool = B.FakeTool()
    go(items([("t1", "c", 0), ("t2", "d", 0), ("t3", "cascade", 0)]), tmp_path / "r.jsonl", tool, budget=400000)
    assert [c[2] for c in tool.calls] == [400000, 400000, 400000]
    assert all(c[3] == LIMITS for c in tool.calls)


def test_the_tool_is_handed_the_budget_when_the_allowance_exactly_equals_it(tmp_path):
    tool = B.FakeTool()
    go(items([("t1", "c", 0)]), tmp_path / "r.jsonl", tool, budget=400000,
       ceilings={"anthropic_microusd": 400000, "darkbloom_microusd": 400000})
    assert [c[2] for c in tool.calls] == [400000]


def test_a_secret_detected_record_stops_the_plan_and_is_still_recorded(tmp_path):
    path = tmp_path / "r.jsonl"
    n = {"i": 0}

    def fn(task, arm, budget, limits):
        n["i"] += 1
        if n["i"] == 2:
            return B.make_record(result="error", winner=None, error="secret_detected", exit_code=1)
        return B.default_record(arm)

    tool = B.FakeTool(fn)
    plan = items([("t1", "d", 0), ("t2", "d", 0), ("t3", "d", 0), ("t4", "d", 0)])
    res = go(plan, path, tool, phase="main", max_infra=100)
    assert res["stopped"] == "kill_criterion" and res["ran"] == 2
    assert len(tool.calls) == 2 and len(read_rows(path)) == 2


def infra_record():
    return B.make_record(result="error", winner=None, exit_code=3, d_ms=100)


def test_more_than_one_infrastructure_failure_in_the_pilot_stops_the_plan(tmp_path):
    path = tmp_path / "r.jsonl"
    tool = B.FakeTool(lambda t, a, b, l: infra_record())
    plan = items([("t%d" % i, "d", 0) for i in range(1, 6)])
    res = go(plan, path, tool, phase="pilot")
    assert res["stopped"] == "kill_criterion" and res["ran"] == 2 and len(tool.calls) == 2


def test_a_single_infrastructure_failure_in_the_pilot_does_not_stop_the_plan(tmp_path):
    n = {"i": 0}

    def fn(task, arm, budget, limits):
        n["i"] += 1
        return infra_record() if n["i"] == 1 else B.default_record(arm)

    res = go(items([("t%d" % i, "d", 0) for i in range(1, 5)]), tmp_path / "r.jsonl", B.FakeTool(fn), phase="pilot")
    assert res["ran"] == 4 and res["stopped"] is None


def test_max_infra_is_taken_as_an_argument(tmp_path):
    tool = B.FakeTool(lambda t, a, b, l: infra_record())
    res = go(items([("t%d" % i, "d", 0) for i in range(1, 6)]), tmp_path / "r.jsonl", tool,
             phase="main", max_infra=3)
    assert res["ran"] == 4 and res["stopped"] == "kill_criterion"


# ------------------------------------------------------------------------ CLI


def test_cli_run_prints_the_projected_worst_case_bill_and_refuses_without_yes(tmp_path):
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps([task_of("t1"), task_of("t2")]))
    results = tmp_path / "results.jsonl"
    proc = subprocess.run(
        [sys.executable, "-m", "evaluation.exp3", "run",
         "--tasks", str(tasks), "--arms", "d,cascade,c", "--reps", "1", "--phase", "pilot", "--seed", "0",
         "--results", str(results), "--work-dir", str(tmp_path / "work"),
         "--per-run-budget-microusd", "400000",
         "--anthropic-ceiling-microusd", "1000000", "--darkbloom-ceiling-microusd", "10000000"],
        cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
    out = proc.stdout + proc.stderr
    # 6 runs: 4 use Anthropic (cascade, c) and 4 use Darkbloom (d, cascade); 4 x 400000 = 1,600,000 each
    assert "1600000" in out or "1.60" in out, out
    assert proc.returncode != 0
    assert not results.exists() or results.read_text() == ""
