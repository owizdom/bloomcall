"""Batch mode tests (spec 0010, acceptance rows B1 to B10).

INTERFACE THE IMPLEMENTER MUST FOLLOW
=====================================

Command
    bloomcall batch JOBS [--budget USD] [--per-job-budget USD] [--out DIR]
    reached through bloomcall.cli.main(["batch", ...], cwd=, env=, stdout=, stderr=).
    JOBS and a relative --out resolve against `cwd`. Defaults: --budget 10.00, --per-job-budget 3.00
    (parsed exactly like single-run --budget into integer micro-dollars), --out
    <cwd>/bloomcall-batch-<UTC time>/. Only these options exist in batch mode. --apply is refused
    with exit 2 and a stderr line that names "--apply"; any other option (--test, ...), a missing
    JOBS or a second positional is invalid_arguments, exit 2. The Darkbloom key rules of a single
    run apply (a missing key is exit 2, before any job). main returns run_batch's return value.
    main resolves `bloomcall.batch.run_batch` as a module attribute at call time (tests replace
    it), calls load_jobs first (so a bad JOBS file exits 2 before run_batch is reached), and
    passes run_batch(jobs, out_dir, total_micro, per_job_micro, run_job, stdout=, stderr=) where
    out_dir is a pathlib.Path and the two budgets are ints.

Module bloomcall.batch
    load_jobs(path, default_repo) -> list[dict]
        Each dict has exactly the keys id, task, test, repo. Line numbers are 1-based physical
        lines. repo defaults to default_repo, id to "job-<line number>". Raises
        BloomError("invalid_jobs") (exc.code == "invalid_jobs") whose str(exc) contains
        "line N" for a line that is not a JSON object, lacks a non-blank string task or test,
        has a non-string repo, or has an id that is not a non-empty string safe as a directory
        name (no "/" and not "." or ".."), and for the second occurrence of a duplicate id
        (explicit ids and defaults count together). The CLI prints "bloomcall: ...line N..." and
        exits 2. contracts.ERRORS gains "invalid_jobs" with exit code 2 and one more entry for the
        refused --apply (exit 2).
    run_batch(jobs, out_dir, total_budget_microusd, per_job_budget_microusd, run_job, *,
              stdout, stderr) -> int
        run_job(job, budget_microusd) -> dict returns the stored run record of that job (the
        shape cascade writes to run.json: result, error, exit_code, patch, winner, elapsed_ms,
        cost{known,unknown,active,accounted _microusd}, darkbloom{...}, claude{...}) plus one extra
        key "run_dir": the absolute path of the directory holding that run's run.json and, when the
        record's "patch" is not null, change.patch. run_job may also raise BloomError(code), any
        other Exception, or KeyboardInterrupt.
        run_batch creates out_dir (and parents), never writes outside it, and per job id writes
        <out_dir>/<id>/ holding run.json (the record) and, only when the record's patch is not
        null, change.patch (the exact bytes). out_dir holds nothing else but results.jsonl and
        report.md (no temporary files left behind).
        Spend of a job is its record's cost.accounted_microusd; its Darkbloom side is
        darkbloom known+unknown+active, its Claude side claude known+unknown+active.
        A job starts only if per_job_budget <= total - spent so far (spent includes the rows
        already in results.jsonl); it then receives exactly per_job_budget as `budget_microusd`.
        Otherwise it is "skipped for budget": it appears in report.md, gets no results.jsonl row
        (so a rerun with more money runs it), gets no run_job call, and the batch carries on.
        results.jsonl: one JSON object per line, appended and flushed (fsynced) once per finished
        job, before the next job starts. Keys: id, status, cost_microusd, darkbloom_microusd,
        claude_microusd, elapsed_ms. status is "passed" (record result "resolved"), "unresolved"
        (record result "unresolved"), "refused" (BloomError dirty_repository, not_repository or
        unsupported_repository), or "infra" (any other BloomError, any other Exception, or a
        record whose error is set and whose exit_code is 3). A refused or infra job with no
        record costs 0 and has elapsed_ms 0 and still gets its own <id>/ directory.
        report.md: a line per job containing the id as a whole word, the status word ("skipped"
        for a budget skip), the Darkbloom cost, the Claude cost and the time of that job; then
        three totals lines, exact formats (money "$%d.%06d" of micro-dollars, time seconds from
        elapsed_ms as "%d.%03ds"):
            Passed: <n>
            Total cost: $<d>.<dddddd>
            Total time: <s>.<mmm>s
        The totals equal the sum over the rows of results.jsonl (resumed rows included).
        Resume: a job id already in results.jsonl is not run again, its row is kept byte for
        byte, and its cost counts against the total.
        Stops: BloomError secret_detected (raised, or a record with that error) ends the batch at
        once with return 2; accounting_error (raised, or record error/result "accounting_error")
        ends it at once with return 3 (the code's own exit code). No later job runs. report.md is
        still written.
        KeyboardInterrupt from run_job, a real SIGINT while a job runs, or a record whose result
        is "cancelled" ends the batch with return 130; rows of finished jobs stay.
        Return value otherwise: 4 if any job was skipped for budget, else 0 (a refused, infra or
        unresolved job does not change that).

End to end: cli.main(["batch", ...], services=None) wires a real run_job that runs each job
exactly as a single run in that job's repo would (same cascade, same preflight, same
secret check on task and test text, state records under HOME as usual).
"""
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_integration import (  # noqa: F401  (make_world is a fixture)
    D_KEY, FIXED, REPO_FILES, STILL_WRONG, TASK, TEST_CMD, G, make_world,
)

ROOT = Path(__file__).resolve().parent.parent


def bb():
    import importlib
    return importlib.import_module("bloomcall.batch")


def cli():
    import importlib
    return importlib.import_module("bloomcall.cli")


def BloomError(code):
    from bloomcall.contracts import BloomError as E
    return E(code)


def usd(micro):
    return "$%d.%06d" % divmod(micro, 1000000)


def secs(ms):
    return "%d.%03ds" % divmod(ms, 1000)


# ------------------------------------------------------------------ fake job runner


def make_record(run_id, result="resolved", error=None, exit_code=0, d=(0, 0, 0), c=(0, 0, 0),
                elapsed_ms=1000, patch=True):
    side = lambda t: {"status": "x", "known_microusd": t[0], "unknown_microusd": t[1],
                      "active_microusd": t[2]}
    return {
        "schema_version": 1, "run_id": run_id, "state": "finished", "result": result,
        "error": error, "exit_code": exit_code, "elapsed_ms": elapsed_ms,
        "winner": "darkbloom" if result == "resolved" else None,
        "patch": {"sha256": "0" * 64, "applied": False} if patch else None,
        "darkbloom": side(d), "claude": side(c),
        "cost": {"known_microusd": d[0] + c[0], "unknown_microusd": d[1] + c[1],
                 "active_microusd": d[2] + c[2], "accounted_microusd": sum(d) + sum(c)},
    }


PATCH_BYTES = b"diff --git a/x b/x\r\n+caf\xc3\xa9 \xff\x00 end\n"


class Runner(object):
    """A scripted run_job. plan: job id -> dict of make_record kwargs (plus spend_all=True to
    bill the whole per-job budget to Darkbloom), an exception instance to raise, or a callable
    (job, budget) -> record. Jobs not in the plan resolve cheaply."""

    def __init__(self, tmp, plan=None):
        self.tmp = Path(tmp) / "runs"
        self.plan = dict(plan or {})
        self.calls = []

    @property
    def ids(self):
        return [job["id"] for job, _ in self.calls]

    def __call__(self, job, budget):
        self.calls.append((dict(job), budget))
        step = self.plan.get(job["id"], {})
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            return step(job, budget)
        kw = dict(step)
        run_id = ("%032x" % (len(self.calls)))
        if kw.pop("spend_all", False):
            kw["d"] = (budget, 0, 0)
        kw.setdefault("d", (100, 0, 0))
        rec = make_record(run_id, **kw)
        run_dir = self.tmp / ("%s-%d" % (job["id"], len(self.calls)))
        run_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(json.dumps(rec))
        if rec["patch"]:
            (run_dir / "change.patch").write_bytes(PATCH_BYTES)
        rec["run_dir"] = str(run_dir)
        return rec


def jobs_for(n, repo="/some/repo", start=1):
    return [{"id": "job-%d" % i, "task": "task %d" % i, "test": "test %d" % i, "repo": repo}
            for i in range(start, start + n)]


def run(tmp, jobs, total, per, runner, out=None):
    out = Path(out) if out else Path(tmp) / "out"
    stdout, stderr = io.StringIO(), io.StringIO()
    code = bb().run_batch(jobs, out, total, per, runner, stdout=stdout, stderr=stderr)
    return code, out, stdout.getvalue(), stderr.getvalue()


def rows(out):
    text = (Path(out) / "results.jsonl").read_text()
    assert text == "" or text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


def totals(report):
    passed = re.search(r"^Passed: (\d+)$", report, re.M)
    cost = re.search(r"^Total cost: \$(\d+)\.(\d{6})$", report, re.M)
    time_ = re.search(r"^Total time: (\d+)\.(\d{3})s$", report, re.M)
    assert passed and cost and time_, report
    return (int(passed.group(1)), int(cost.group(1)) * 1000000 + int(cost.group(2)),
            int(time_.group(1)) * 1000 + int(time_.group(2)))


def line_of(report, job_id):
    hits = [l for l in report.splitlines()
            if re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(job_id), l)]
    assert len(hits) == 1, (job_id, hits, report)
    return hits[0]


def listing(path):
    return sorted(p.name for p in Path(path).iterdir())


# ------------------------------------------------------------------------------- B1


def test_b1_three_green_jobs_layout_rows_and_report(tmp_path):
    plan = {"job-%d" % i: {"d": (100 * i + 7, 0, 0), "c": (50 + i, 0, 0), "elapsed_ms": 1500 * i}
            for i in (1, 2, 3)}
    runner = Runner(tmp_path, plan)
    code, out, stdout, stderr = run(tmp_path, jobs_for(3), 10000000, 3000000, runner)
    assert code == 0, (stdout, stderr)
    assert runner.ids == ["job-1", "job-2", "job-3"]
    assert listing(out) == ["job-1", "job-2", "job-3", "report.md", "results.jsonl"]
    for i in (1, 2, 3):
        d = out / ("job-%d" % i)
        assert listing(d) == ["change.patch", "run.json"]
        assert (d / "change.patch").read_bytes() == PATCH_BYTES
        assert json.loads((d / "run.json").read_text())["result"] == "resolved"
    got = rows(out)
    assert [r["id"] for r in got] == ["job-1", "job-2", "job-3"]
    assert [r["status"] for r in got] == ["passed"] * 3
    assert [r["darkbloom_microusd"] for r in got] == [107, 207, 307]
    assert [r["claude_microusd"] for r in got] == [51, 52, 53]
    assert [r["cost_microusd"] for r in got] == [158, 259, 360]
    assert [r["elapsed_ms"] for r in got] == [1500, 3000, 4500]
    report = (out / "report.md").read_text()
    assert totals(report) == (3, 158 + 259 + 360, 9000)
    assert totals(report) == (sum(r["status"] == "passed" for r in got),
                              sum(r["cost_microusd"] for r in got),
                              sum(r["elapsed_ms"] for r in got))
    for r in got:
        line = line_of(report, r["id"])
        assert "passed" in line
        assert usd(r["darkbloom_microusd"]) in line and usd(r["claude_microusd"]) in line
        assert secs(r["elapsed_ms"]) in line


def test_b1_a_job_without_a_patch_gets_run_json_only_and_is_not_counted_passed(tmp_path):
    runner = Runner(tmp_path, {"job-2": {"result": "unresolved", "exit_code": 1, "patch": False,
                                         "d": (900, 0, 0), "elapsed_ms": 2500}})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, runner)
    assert code == 0  # B10: every job ran, pass or not
    assert listing(out / "job-2") == ["run.json"]
    assert listing(out / "job-1") == ["change.patch", "run.json"]
    got = rows(out)
    assert [r["status"] for r in got] == ["passed", "unresolved", "passed"]
    report = (out / "report.md").read_text()
    assert "unresolved" in line_of(report, "job-2")
    assert totals(report)[0] == 2


def test_results_jsonl_is_appended_and_flushed_after_each_job(tmp_path):
    seen = []

    def probe(job, budget):
        path = tmp_path / "out" / "results.jsonl"
        seen.append((job["id"], [json.loads(l)["id"] for l in path.read_text().splitlines()]
                     if path.exists() else None))
        return runner_inner(job, budget)

    runner_inner = Runner(tmp_path)
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, probe)
    assert code == 0
    assert seen == [("job-1", []), ("job-2", ["job-1"]), ("job-3", ["job-1", "job-2"])] or \
        seen == [("job-1", None), ("job-2", ["job-1"]), ("job-3", ["job-1", "job-2"])]


def test_jobs_run_in_file_order_and_receive_their_dict_and_the_per_job_budget(tmp_path):
    jobs = jobs_for(3, repo="/r")
    runner = Runner(tmp_path)
    run(tmp_path, jobs, 10000000, 2000000, runner)
    assert [(j, b) for j, b in runner.calls] == [(job, 2000000) for job in jobs]
    assert all(isinstance(b, int) for _, b in runner.calls)


# ------------------------------------------------------------------------------- B2


def test_b2_total_fits_two_per_job_budgets_third_is_skipped_exit_4(tmp_path):
    runner = Runner(tmp_path, {i["id"]: {"spend_all": True} for i in jobs_for(3)})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 2500000, 1000000, runner)
    assert code == 4
    assert runner.ids == ["job-1", "job-2"]
    assert [r["id"] for r in rows(out)] == ["job-1", "job-2"]
    report = (out / "report.md").read_text()
    assert "skipped" in line_of(report, "job-3")
    assert totals(report) == (2, 2000000, 2000)


def test_exact_fit_still_starts_and_a_skip_does_not_stop_later_jobs(tmp_path):
    # left == per-job budget runs; a job costing little after a skip cannot happen since the
    # check is on what is left, so every later job is skipped too once one does not fit.
    runner = Runner(tmp_path, {i["id"]: {"spend_all": True} for i in jobs_for(3)})
    code, out, _o, _e = run(tmp_path, jobs_for(2), 2000000, 1000000, runner)
    assert code == 0 and runner.ids == ["job-1", "job-2"]
    runner = Runner(tmp_path / "b", {i["id"]: {"spend_all": True} for i in jobs_for(4)})
    code, out, _o, _e = run(tmp_path / "b", jobs_for(4), 2500000, 1000000, runner)
    assert code == 4 and runner.ids == ["job-1", "job-2"]
    report = (out / "report.md").read_text()
    assert "skipped" in line_of(report, "job-3") and "skipped" in line_of(report, "job-4")


def test_per_job_budget_larger_than_the_total_skips_everything_exit_4(tmp_path):
    runner = Runner(tmp_path)
    code, out, _o, _e = run(tmp_path, jobs_for(2), 500000, 1000000, runner)
    assert code == 4 and runner.calls == []
    assert rows(out) == []
    report = (out / "report.md").read_text()
    assert "skipped" in line_of(report, "job-1") and "skipped" in line_of(report, "job-2")
    assert totals(report) == (0, 0, 0)


def test_budget_arithmetic_is_exact_integer_microdollars(tmp_path):
    # 0.3 total, 0.1 per job: float arithmetic leaves 0.3-0.1-0.1-0.1 != 0.
    runner = Runner(tmp_path, {i["id"]: {"spend_all": True} for i in jobs_for(3)})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 300000, 100000, runner)
    assert code == 0 and runner.ids == ["job-1", "job-2", "job-3"]
    assert [b for _, b in runner.calls] == [100000] * 3
    assert totals((out / "report.md").read_text())[1] == 300000
    # one micro-dollar short of the third job
    runner = Runner(tmp_path / "b", {i["id"]: {"spend_all": True} for i in jobs_for(3)})
    code, out, _o, _e = run(tmp_path / "b", jobs_for(3), 299999, 100000, runner)
    assert code == 4 and runner.ids == ["job-1", "job-2"]


def test_real_spend_not_the_per_job_cap_is_what_leaves_the_total(tmp_path):
    runner = Runner(tmp_path, {"job-1": {"d": (10, 0, 0)}, "job-2": {"d": (20, 0, 0)}})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 1000040, 1000000, runner)
    assert code == 0 and runner.ids == ["job-1", "job-2", "job-3"]  # 1000040-30 >= 1000000


def test_unknown_and_active_spend_count_as_spent(tmp_path):
    runner = Runner(tmp_path, {"job-1": {"d": (400000, 500000, 0), "c": (0, 0, 100000)}})
    code, out, _o, _e = run(tmp_path, jobs_for(2), 1500000, 1000000, runner)
    assert code == 4 and runner.ids == ["job-1"]
    got = rows(out)
    assert got[0]["cost_microusd"] == 1000000
    assert got[0]["darkbloom_microusd"] == 900000 and got[0]["claude_microusd"] == 100000


# ------------------------------------------------------------------------------- B3


def test_b3_resume_skips_finished_jobs_and_counts_their_spend(tmp_path):
    spend = {i["id"]: {"spend_all": True} for i in jobs_for(3)}
    first = Runner(tmp_path / "1", dict(spend, **{"job-3": KeyboardInterrupt()}))
    # The first run needs room for job-3 to start, so it can be interrupted there (3.5M total).
    code, out, _o, _e = run(tmp_path, jobs_for(3), 3500000, 1000000, first, out=tmp_path / "out")
    assert code == 130 and first.ids == ["job-1", "job-2", "job-3"]
    before = (out / "results.jsonl").read_bytes()
    assert [r["id"] for r in rows(out)] == ["job-1", "job-2"]
    # Resume with a 2.5M total: the 2.0M already spent counts, so 0.5M cannot cover a 1.0M job.
    second = Runner(tmp_path / "2", spend)
    code, out, _o, _e = run(tmp_path, jobs_for(3), 2500000, 1000000, second, out=out)
    assert code == 4
    assert second.calls == []
    assert (out / "results.jsonl").read_bytes() == before
    report = (out / "report.md").read_text()
    assert "skipped" in line_of(report, "job-3")
    assert totals(report) == (2, 2000000, 2000)


def test_b3_resume_runs_only_what_is_left_and_totals_cover_all_jobs(tmp_path):
    plan = {"job-1": {"d": (111, 0, 0), "elapsed_ms": 1000},
            "job-2": {"d": (222, 0, 0), "elapsed_ms": 2000},
            "job-3": {"d": (333, 0, 0), "elapsed_ms": 4000}}
    first = Runner(tmp_path / "1", dict(plan, **{"job-3": KeyboardInterrupt()}))
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, first)
    assert code == 130
    kept = (out / "results.jsonl").read_bytes()
    second = Runner(tmp_path / "2", plan)
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, second, out=out)
    assert code == 0
    assert second.ids == ["job-3"]
    assert (out / "results.jsonl").read_bytes().startswith(kept)
    assert [r["id"] for r in rows(out)] == ["job-1", "job-2", "job-3"]
    assert listing(out) == ["job-1", "job-2", "job-3", "report.md", "results.jsonl"]
    assert listing(out / "job-3") == ["change.patch", "run.json"]
    assert totals((out / "report.md").read_text()) == (3, 666, 7000)


def test_b3_resume_with_more_money_runs_the_job_that_was_skipped_for_budget(tmp_path):
    spend = {i["id"]: {"spend_all": True} for i in jobs_for(3)}
    code, out, _o, _e = run(tmp_path, jobs_for(3), 2500000, 1000000, Runner(tmp_path / "1", spend))
    assert code == 4
    second = Runner(tmp_path / "2", spend)
    code, out, _o, _e = run(tmp_path, jobs_for(3), 3000000, 1000000, second, out=out)
    assert second.ids == ["job-3"] and code == 0
    assert totals((out / "report.md").read_text())[0] == 3


def test_b3_a_complete_batch_rerun_runs_nothing_and_changes_nothing(tmp_path):
    code, out, _o, _e = run(tmp_path, jobs_for(2), 10000000, 3000000, Runner(tmp_path / "1"))
    rows_before = (out / "results.jsonl").read_bytes()
    again = Runner(tmp_path / "2")
    code, out, _o, _e = run(tmp_path, jobs_for(2), 10000000, 3000000, again, out=out)
    assert code == 0 and again.calls == []
    assert (out / "results.jsonl").read_bytes() == rows_before
    assert totals((out / "report.md").read_text())[0] == 2


# ------------------------------------------------------------------------------- B4


def test_b4_dirty_repository_refuses_that_job_and_the_others_run(tmp_path):
    runner = Runner(tmp_path, {"job-2": BloomError("dirty_repository")})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, runner)
    assert code == 0
    assert runner.ids == ["job-1", "job-2", "job-3"]
    got = rows(out)
    assert [r["status"] for r in got] == ["passed", "refused", "passed"]
    assert got[1]["cost_microusd"] == 0 and got[1]["elapsed_ms"] == 0
    assert (out / "job-2").is_dir() and "change.patch" not in listing(out / "job-2")
    report = (out / "report.md").read_text()
    assert "refused" in line_of(report, "job-2")
    assert totals(report)[0] == 2


@pytest.mark.parametrize("code_", ["not_repository", "unsupported_repository"])
def test_b4_other_repository_refusals_are_refused_too(tmp_path, code_):
    runner = Runner(tmp_path, {"job-1": BloomError(code_)})
    code, out, _o, _e = run(tmp_path, jobs_for(2), 10000000, 3000000, runner)
    assert code == 0 and runner.ids == ["job-1", "job-2"]
    assert [r["status"] for r in rows(out)] == ["refused", "passed"]


# ------------------------------------------------------------------------------- B5


INFRA_STEPS = {
    "record": {"result": "error", "error": "price_unavailable", "exit_code": 3, "patch": False,
               "elapsed_ms": 700},
    "raised_bloom": BloomError("price_unavailable"),
    "raised_sandbox": BloomError("sandbox_unavailable"),
    "raised_other": RuntimeError("boom"),
}


@pytest.mark.parametrize("name", sorted(INFRA_STEPS))
def test_b5_infrastructure_error_does_not_stop_the_batch(tmp_path, name):
    runner = Runner(tmp_path, {"job-2": INFRA_STEPS[name]})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, runner)
    assert code == 0
    assert runner.ids == ["job-1", "job-2", "job-3"]
    assert [r["status"] for r in rows(out)] == ["passed", "infra", "passed"]
    assert (out / "job-2").is_dir() and "change.patch" not in listing(out / "job-2")
    report = (out / "report.md").read_text()
    assert "infra" in line_of(report, "job-2")
    assert totals(report)[0] == 2


def test_b5_an_infra_record_keeps_its_own_cost_and_time(tmp_path):
    runner = Runner(tmp_path, {"job-1": INFRA_STEPS["record"]})
    code, out, _o, _e = run(tmp_path, jobs_for(2), 10000000, 3000000, runner)
    got = rows(out)
    assert got[0]["status"] == "infra" and got[0]["darkbloom_microusd"] == 100
    assert got[0]["elapsed_ms"] == 700
    assert json.loads((out / "job-1" / "run.json").read_text())["error"] == "price_unavailable"


# ------------------------------------------------------------------------------- B6


STOPS = {
    "secret_raised": (BloomError("secret_detected"), 2),
    "secret_record": ({"result": "error", "error": "secret_detected", "exit_code": 2,
                       "patch": False}, 2),
    "accounting_raised": (BloomError("accounting_error"), 3),
    "accounting_record": ({"result": "accounting_error", "error": "accounting_error",
                           "exit_code": 3, "patch": False, "d": (5000, 0, 0)}, 3),
}


@pytest.mark.parametrize("name", sorted(STOPS))
def test_b6_key_leak_or_accounting_error_stops_the_batch_at_once(tmp_path, name):
    step, expected = STOPS[name]
    runner = Runner(tmp_path, {"job-2": step})
    code, out, _o, _e = run(tmp_path, jobs_for(4), 10000000, 3000000, runner)
    assert code == expected
    assert runner.ids == ["job-1", "job-2"]
    assert rows(out)[0]["id"] == "job-1"
    assert "job-3" not in listing(out) and "job-4" not in listing(out)
    assert (out / "report.md").is_file()


# ------------------------------------------------------------------------------- B7


def write_jobs(path, lines):
    Path(path).write_text("".join(l + "\n" for l in lines))
    return Path(path)


def test_b7_load_jobs_fills_defaults_and_keeps_explicit_values(tmp_path):
    p = write_jobs(tmp_path / "jobs.jsonl", [
        json.dumps({"task": "a", "test": "t1"}),
        json.dumps({"task": "b", "test": "t2", "repo": "/x/y", "id": "alpha"}),
        json.dumps({"id": "c3", "test": "t3", "task": "c"}),
    ])
    jobs = bb().load_jobs(p, tmp_path / "default")
    assert [sorted(j) for j in jobs] == [["id", "repo", "task", "test"]] * 3
    assert [j["id"] for j in jobs] == ["job-1", "alpha", "c3"]
    assert [(j["task"], j["test"]) for j in jobs] == [("a", "t1"), ("b", "t2"), ("c", "t3")]
    assert Path(jobs[0]["repo"]) == tmp_path / "default"
    assert Path(jobs[1]["repo"]) == Path("/x/y")
    assert Path(jobs[2]["repo"]) == tmp_path / "default"


GOOD = json.dumps({"task": "a", "test": "t"})
BAD_LINES = [
    "not json", "[1, 2]", '"a string"', "{", json.dumps({"task": "a"}),
    json.dumps({"test": "t"}), json.dumps({"task": 1, "test": "t"}),
    json.dumps({"task": "a", "test": ["t"]}), json.dumps({"task": "   ", "test": "t"}),
    json.dumps({"task": "a", "test": ""}), json.dumps({"task": "a", "test": "t", "repo": 5}),
    json.dumps({"task": "a", "test": "t", "id": ""}),
    json.dumps({"task": "a", "test": "t", "id": 7}),
    json.dumps({"task": "a", "test": "t", "id": "a/b"}),
    json.dumps({"task": "a", "test": "t", "id": ".."}),
]


@pytest.mark.parametrize("bad", BAD_LINES)
def test_b7_malformed_line_is_invalid_jobs_naming_the_line(tmp_path, bad):
    p = write_jobs(tmp_path / "jobs.jsonl", [GOOD, bad, GOOD])
    with pytest.raises(Exception) as info:
        bb().load_jobs(p, tmp_path)
    assert getattr(info.value, "code", None) == "invalid_jobs"
    assert re.search(r"\bline 2\b", str(info.value), re.I), str(info.value)


def test_b7_duplicate_explicit_ids_name_the_second_line(tmp_path):
    p = write_jobs(tmp_path / "jobs.jsonl", [
        json.dumps({"id": "x", "task": "a", "test": "t"}), GOOD,
        json.dumps({"id": "x", "task": "a", "test": "t"})])
    with pytest.raises(Exception) as info:
        bb().load_jobs(p, tmp_path)
    assert info.value.code == "invalid_jobs" and re.search(r"\bline 3\b", str(info.value), re.I)


def test_b7_an_explicit_id_colliding_with_a_default_id_is_a_duplicate(tmp_path):
    p = write_jobs(tmp_path / "jobs.jsonl", [
        json.dumps({"id": "job-2", "task": "a", "test": "t"}), GOOD])
    with pytest.raises(Exception) as info:
        bb().load_jobs(p, tmp_path)
    assert info.value.code == "invalid_jobs" and re.search(r"\bline 2\b", str(info.value), re.I)


def test_b7_missing_jobs_file_is_invalid_jobs(tmp_path):
    with pytest.raises(Exception) as info:
        bb().load_jobs(tmp_path / "nope.jsonl", tmp_path)
    assert getattr(info.value, "code", None) == "invalid_jobs"


# ---------------------------------------------------------------- CLI wiring (run_batch stubbed)

ENV = {"DARKBLOOM_API_KEY": "sk-dark-batch-wiring-0001", "HOME": "/nonexistent-home"}


class Capture(object):
    def __init__(self, monkeypatch, code=0):
        self.calls = []
        outer = self

        def fake(jobs, out_dir, total, per, run_job, *, stdout, stderr):
            outer.calls.append({"jobs": jobs, "out": Path(out_dir), "total": total, "per": per,
                                "run_job": run_job})
            return code

        monkeypatch.setattr(bb(), "run_batch", fake)


def main(argv, cwd, env=None, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = cli().main(argv, cwd=Path(cwd), env=ENV if env is None else env, stdout=out, stderr=err, **kw)
    return code, out.getvalue(), err.getvalue()


def jobs_file(cwd, name="jobs.jsonl", lines=None):
    write_jobs(Path(cwd) / name, lines or [GOOD, GOOD])
    return name


def test_cli_defaults_ten_dollars_three_per_job_and_a_timestamped_out_dir_under_cwd(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    code, out, err = main(["batch", jobs_file(tmp_path)], tmp_path)
    assert code == 0, err
    (call,) = cap.calls
    assert call["total"] == 10000000 and call["per"] == 3000000
    assert type(call["total"]) is int and type(call["per"]) is int
    assert call["out"].parent.resolve() == tmp_path.resolve()
    assert re.fullmatch(r"bloomcall-batch-.+", call["out"].name)
    assert [j["id"] for j in call["jobs"]] == ["job-1", "job-2"]
    assert all(Path(j["repo"]).resolve() == tmp_path.resolve() for j in call["jobs"])
    assert callable(call["run_job"])


def test_cli_flags_become_integer_microdollars_and_out_is_relative_to_cwd(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    code, _o, err = main(["batch", jobs_file(tmp_path), "--budget", "0.3", "--per-job-budget",
                          "0.000001", "--out", "results/here"], tmp_path)
    assert code == 0, err
    call = cap.calls[0]
    assert (call["total"], call["per"]) == (300000, 1)
    assert call["out"].resolve() == (tmp_path / "results" / "here").resolve()
    code, _o, err = main(["batch", "--out=o2", "--budget=1.5", jobs_file(tmp_path),
                          "--per-job-budget=0.5"], tmp_path)
    assert code == 0 and (cap.calls[1]["total"], cap.calls[1]["per"]) == (1500000, 500000)


@pytest.mark.parametrize("code_", [0, 4, 130, 2])
def test_cli_returns_run_batchs_exit_code(tmp_path, monkeypatch, code_):
    Capture(monkeypatch, code=code_)
    assert main(["batch", jobs_file(tmp_path)], tmp_path)[0] == code_


def test_b7_bad_jobs_line_exits_2_naming_the_line_before_any_job(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    name = jobs_file(tmp_path, lines=[GOOD, GOOD, "{oops"])
    code, out, err = main(["batch", name, "--out", str(tmp_path / "o")], tmp_path)
    assert code == 2 and cap.calls == []
    assert re.search(r"\bline 3\b", err, re.I), err
    assert err.startswith("bloomcall: ") and err.count("\n") == 1
    assert not (tmp_path / "o").exists()


def test_b7_duplicate_id_exits_2_naming_the_line_before_any_job(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    dup = json.dumps({"id": "same", "task": "a", "test": "t"})
    name = jobs_file(tmp_path, lines=[dup, dup])
    code, out, err = main(["batch", name], tmp_path)
    assert code == 2 and cap.calls == [] and re.search(r"\bline 2\b", err, re.I), err


def test_b8_apply_is_refused_in_batch_mode(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    for argv in (["batch", "--apply", jobs_file(tmp_path)], ["batch", jobs_file(tmp_path), "--apply"]):
        code, out, err = main(argv + ["--out", str(tmp_path / "o")], tmp_path)
        assert code == 2 and cap.calls == []
        assert "--apply" in err and err.startswith("bloomcall: ") and err.count("\n") == 1
    assert not (tmp_path / "o").exists()


@pytest.mark.parametrize("extra", [
    ["--test", "true"], ["--max-turns", "5"], ["--timeout", "5"], ["--bogus"],
    ["--budget", "abc"], ["--budget", "0"], ["--budget", "100.01"], ["--per-job-budget", "0"],
    ["--per-job-budget", "1."], ["--budget", "1", "--budget", "2"],
])
def test_bad_batch_options_exit_2_and_run_nothing(tmp_path, monkeypatch, extra):
    cap = Capture(monkeypatch)
    code, out, err = main(["batch", jobs_file(tmp_path)] + extra, tmp_path)
    assert code == 2 and cap.calls == [] and err.startswith("bloomcall: ")


@pytest.mark.parametrize("argv", [["batch"], ["batch", "a.jsonl", "b.jsonl"]])
def test_missing_or_extra_jobs_argument_exits_2(tmp_path, monkeypatch, argv):
    cap = Capture(monkeypatch)
    jobs_file(tmp_path, "a.jsonl"), jobs_file(tmp_path, "b.jsonl")
    code, out, err = main(argv, tmp_path)
    assert code == 2 and cap.calls == []


def test_missing_darkbloom_key_exits_2_before_any_job(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    code, out, err = main(["batch", jobs_file(tmp_path)], tmp_path, env={"HOME": "/nonexistent-home"})
    assert code == 2 and cap.calls == []
    assert "DARKBLOOM_API_KEY is required" in err


# ------------------------------------------------------------------------------ B10


def test_b10_exit_codes_zero_when_every_job_ran_pass_or_not(tmp_path):
    runner = Runner(tmp_path, {"job-1": {"result": "unresolved", "exit_code": 1, "patch": False},
                               "job-2": BloomError("dirty_repository"),
                               "job-3": RuntimeError("x")})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, runner)
    assert code == 0 and runner.ids == ["job-1", "job-2", "job-3"]


def test_b10_keyboard_interrupt_exits_130_and_keeps_the_finished_jobs(tmp_path):
    runner = Runner(tmp_path, {"job-2": KeyboardInterrupt()})
    code, out, _o, _e = run(tmp_path, jobs_for(4), 10000000, 3000000, runner)
    assert code == 130
    assert runner.ids == ["job-1", "job-2"]
    assert [r["id"] for r in rows(out)] == ["job-1"]
    assert listing(out / "job-1") == ["change.patch", "run.json"]
    assert "job-3" not in listing(out)


def test_b10_a_cancelled_record_stops_the_batch_with_130(tmp_path):
    runner = Runner(tmp_path, {"job-2": {"result": "cancelled", "exit_code": 130,
                                         "error": "cancelled", "patch": False}})
    code, out, _o, _e = run(tmp_path, jobs_for(3), 10000000, 3000000, runner)
    assert code == 130 and runner.ids == ["job-1", "job-2"]
    assert rows(out)[0]["id"] == "job-1"


SIGINT_SCRIPT = r"""
import io, json, os, signal, sys, time
sys.path.insert(0, sys.argv[1])
from bloomcall import batch
record = json.loads(sys.argv[3])
ran = []
def run_job(job, budget):
    ran.append(job["id"])
    if job["id"] == "job-2":
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(30)
    return dict(record, run_dir=sys.argv[4])
jobs = [{"id": "job-%d" % i, "task": "t", "test": "t", "repo": "/r"} for i in (1, 2, 3)]
code = batch.run_batch(jobs, sys.argv[2], 10000000, 3000000, run_job,
                       stdout=io.StringIO(), stderr=io.StringIO())
open(os.path.join(sys.argv[2], "..", "ran.txt"), "w").write(",".join(ran))
sys.exit(code)
"""


def test_b10_a_real_sigint_exits_130_with_finished_jobs_kept(tmp_path):
    rec = make_record("0" * 32, patch=False)
    run_dir = tmp_path / "rd"
    run_dir.mkdir()
    (run_dir / "run.json").write_text(json.dumps(rec))
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, "-c", SIGINT_SCRIPT, str(ROOT), str(out), json.dumps(rec), str(run_dir)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, cwd=str(tmp_path))
    assert proc.returncode == 130, proc.stderr.decode()
    assert (tmp_path / "ran.txt").read_text() == "job-1,job-2"
    assert [r["id"] for r in rows(out)] == ["job-1"]


# ------------------------------------------------------------------------------- B9


def test_b9_no_key_value_in_any_output_file_from_a_leaking_job(tmp_path):
    key = "sk-dark-FAKE-SENTINEL-b9"
    runner = Runner(tmp_path, {"job-2": {"result": "error", "error": "secret_detected",
                                          "exit_code": 2, "patch": False}})
    jobs = jobs_for(3)
    jobs[1]["task"] = "please use " + key
    jobs[1]["test"] = "echo " + key
    code, out, stdout, stderr = run(tmp_path, jobs, 10000000, 3000000, runner)
    assert code == 2
    blobs = [stdout, stderr]
    for dirpath, _d, files in os.walk(str(out)):
        for name in files:
            blobs.append((Path(dirpath) / name).read_text(errors="replace"))
    assert len(blobs) >= 5
    assert not any(key in b for b in blobs)


# ----------------------------------------------------------- end to end through cli.main


def batch_argv(w, jobs_path, out, *extra):
    return ["batch", str(jobs_path), "--out", str(out), "--budget", "1", "--per-job-budget", "0.5"] \
        + list(extra)


def write_job_lines(path, specs):
    write_jobs(path, [json.dumps(s) for s in specs])
    return path


def test_e2e_one_green_and_one_red_job_on_the_darkbloom_only_path(make_world, tmp_path):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "green", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)},
        {"id": "red", "task": TASK, "test": "exit 1", "repo": str(w.repo)},
    ])
    out = tmp_path / "batch-out"
    code, stdout, stderr = w.run(batch_argv(w, jobs, out), env=w.env(ANTHROPIC_API_KEY=None))
    assert code == 0, (stdout, stderr)
    assert listing(out) == ["green", "red", "report.md", "results.jsonl"]
    assert listing(out / "green") == ["change.patch", "run.json"]
    assert listing(out / "red") == ["run.json"]
    patch = (out / "green" / "change.patch").read_bytes()
    assert b"calc.py" in patch and b"+    return a + b" in patch
    got = rows(out)
    assert [(r["id"], r["status"]) for r in got] == [("green", "passed"), ("red", "unresolved")]
    assert len(w.provider.chat_requests) == 2
    assert len(w.run_dirs()) == 2
    for r in got:
        rec = json.loads((out / r["id"] / "run.json").read_text())
        assert rec["claude"]["status"] == "not_started" and rec["mode"] == "darkbloom_only"
        d, c = rec["darkbloom"], rec["claude"]
        assert r["darkbloom_microusd"] == d["known_microusd"] + d["unknown_microusd"] + d["active_microusd"]
        assert r["claude_microusd"] == 0
        assert r["cost_microusd"] == rec["cost"]["accounted_microusd"] > 0
        assert r["elapsed_ms"] == rec["elapsed_ms"]
    report = (out / "report.md").read_text()
    assert totals(report) == (1, sum(r["cost_microusd"] for r in got),
                              sum(r["elapsed_ms"] for r in got))
    assert "passed" in line_of(report, "green") and "unresolved" in line_of(report, "red")
    w.assert_checkout_untouched()


def test_e2e_dirty_repo_is_refused_and_a_key_in_a_task_stops_the_batch(make_world, tmp_path):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    dirty = G.make_repo(tmp_path / "dirty", REPO_FILES)
    (dirty / "junk.txt").write_text("untracked\n")
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "first", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)},
        {"id": "dirty", "task": TASK, "test": TEST_CMD, "repo": str(dirty)},
        {"id": "leak", "task": "use " + D_KEY, "test": TEST_CMD, "repo": str(w.repo)},
        {"id": "never", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)},
    ])
    out = tmp_path / "batch-out"
    code, stdout, stderr = w.run(batch_argv(w, jobs, out), env=w.env(ANTHROPIC_API_KEY=None))
    assert code == 2, (stdout, stderr)
    got = rows(out)
    assert [(r["id"], r["status"]) for r in got[:2]] == [("first", "passed"), ("dirty", "refused")]
    assert "never" not in listing(out)
    assert len(w.provider.chat_requests) == 1  # only "first" reached Darkbloom
    assert (out / "report.md").is_file()
    assert not (dirty / "change.patch").exists() and G.out(dirty, "worktree", "list").count("\n") == 0
    # B9: the key sits in the jobs file only; no output file and no stream repeats it.
    blobs = [stdout.encode(), stderr.encode()]
    for dirpath, _d, files in os.walk(str(out)):
        for name in files:
            blobs.append((Path(dirpath) / name).read_bytes())
    assert len(blobs) > 4
    assert not any(D_KEY.encode() in b for b in blobs)
