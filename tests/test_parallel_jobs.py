"""Parallel jobs in batch mode (spec 0013, acceptance rows P1 to P9).

INTERFACE THE IMPLEMENTER MUST FOLLOW
=====================================

Command
    bloomcall batch JOBS [--budget USD] [--per-job-budget USD] [--out DIR] [--jobs N]
    N is an integer from 1 to 16, default 1, also accepted as --jobs=N. Any other value (0, 17,
    x, -1, 1.5, empty) exits 2 with the ERRORS entry "invalid_jobs_count" (exit code 2), before
    anything is created. cli._batch calls bloomcall.batch.run_batch(..., stdout=, stderr=) and
    passes parallel=N only when N is above 1 or always; the tests read kwargs.get("parallel", 1).

bloomcall.batch.run_batch(jobs, out_dir, total, per_job, run_job, *, stdout, stderr, parallel=1)
    parallel=1 is today's serial in-process loop. With parallel > 1 it calls run_job(job, budget)
    from up to `parallel` worker threads at once, starting jobs in file order. A job starts only
    if per_job <= total - spent_by_finished_jobs - per_job * (jobs still running); a job that does
    not fit waits for a running job to finish and is skipped for budget (report line, no row,
    exit 4) only when nothing is running and it still does not fit. Each finished job appends
    one row to results.jsonl under a lock, flushed, in the order jobs finish. report.md lists jobs
    in file order. On a stop condition (a record or an exception with secret_detected or
    accounting_error, or SIGINT to the batch) no new job starts and, if run_job has an attribute
    `stop`, stop(job) is called once for each job still running (a callable taking the job dict);
    the batch then waits for every worker. A job that ends that way returns a record whose result
    is "cancelled"; the batch writes a row with status "cancelled" and the record's accounted
    spend (ruling 70). Exit codes keep ruling 66: 2 leak, 3 accounting, 130 SIGINT or cancelled,
    4 skipped for budget, else 0. Without a `stop` attribute running jobs are simply waited for.

Real run_job (cli._batch), parallel > 1
    Runs each job as a child process, `python -m bloomcall --budget B --test TEST TASK`, with the
    job's repo as cwd and the batch's env (the env given to main, not os.environ), reads the
    "Record:" line of its stdout, loads that run record and returns it plus run_dir. It has an
    attribute `stop(job)` that sends SIGINT to that child's process group. Task and test are
    checked for key values before the child starts. With parallel == 1 the in-process path is
    unchanged (cli.execute is called in the batch process).

Cross-process locks (fcntl.flock, exclusive, blocking)
    runner._real_git_dir holds <state root>/bin.lock while it checks or rebuilds.
    workspace.create_workspace and workspace.remove_workspace hold
    <state root>/locks/<sha256 hexdigest of the utf-8 real path of the repository root>.lock
    around their git worktree add and remove.
    <state root> is $HOME/.local/state/bloomcall. Lock files are created on demand.

Timing tolerances
    Overlap is proved by structure first (a threading.Barrier that only releases when all jobs
    run at once, a max-concurrency counter) and by wall time second, with at least 1.5 s of
    slack between the parallel and the serial expectation. Finish orders are separated by 0.25 s.
    Blocking tests (locks) hold the lock for 1.0 s and look at a process that has already said it
    is about to act: an unlocked implementation finishes in a few tens of milliseconds.
"""
import fcntl
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.test_batch import make_record, rows, totals
from tests.test_integration import (  # noqa: F401  (make_world is a fixture)
    C_KEY, D_KEY, FIXED, G, REPO_FILES, STILL_WRONG, TASK, TEST_CMD, descendants, make_world,
)

ROOT = Path(__file__).resolve().parent.parent
FIX = Path(__file__).resolve().parent / "fixtures" / "parallel"


def bb():
    import importlib
    return importlib.import_module("bloomcall.batch")


def cli():
    import importlib
    return importlib.import_module("bloomcall.cli")


def BloomError(code):
    from bloomcall.contracts import BloomError as E
    return E(code)


# ------------------------------------------------------------------ the fake run_job


class Fake(object):
    """A run_job for threads. behaviours: job id -> fn(job, budget, fake) -> record; jobs not
    listed use `default`. Tracks how many run at once and what each start saw."""

    def __init__(self, behaviours=None, default=None, stoppable=True, per=None, total=None):
        self.lock = threading.Lock()
        self.running = 0
        self.max_running = 0
        self.calls = []        # (job id, budget)
        self.started = []      # job ids in start order
        self.starts = []       # (job id, running incl. itself, spend of jobs finished before)
        self.stopped = []      # job ids stop() was called for
        self.finished_spend = 0
        self.behaviours = dict(behaviours or {})
        self.default = default or (lambda job, budget, fake: rec_for(job, 0.05, 100))
        self._events = {}
        if stoppable:
            self.stop = self._stop

    def event(self, job_id):
        with self.lock:
            return self._events.setdefault(job_id, threading.Event())

    def _stop(self, job):
        with self.lock:
            self.stopped.append(job["id"])
        self.event(job["id"]).set()

    def wait_started(self, ids, seconds=10):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            with self.lock:
                if set(ids) <= set(self.started):
                    return True
            time.sleep(0.01)
        return False

    def __call__(self, job, budget):
        with self.lock:
            self.running += 1
            self.max_running = max(self.max_running, self.running)
            self.calls.append((job["id"], budget))
            self.started.append(job["id"])
            self.starts.append((job["id"], self.running, self.finished_spend))
        record = None
        try:
            fn = self.behaviours.get(job["id"], self.default)
            record = fn(job, budget, self)
            return record
        finally:
            with self.lock:
                self.running -= 1
                if record is not None:
                    self.finished_spend += record["cost"]["accounted_microusd"]

    @property
    def ids(self):
        return [i for i, _ in self.calls]


def rec_for(job, sleep, spend, result="resolved", error=None, exit_code=0):
    time.sleep(sleep)
    n = int(job["id"].split("-")[-1])
    return make_record("%032x" % n, result=result, error=error, exit_code=exit_code,
                       d=(spend, 0, 0), patch=False)


def cancelled(job, spend=500):
    return rec_for(job, 0, spend, result="cancelled", error="cancelled", exit_code=130)


def jobs_n(n):
    return [{"id": "job-%d" % i, "task": "task %d" % i, "test": "test %d" % i, "repo": "/r"}
            for i in range(1, n + 1)]


def run_parallel(tmp, jobs, total, per, fake, parallel, out=None):
    out = Path(out) if out else Path(tmp) / "out"
    stdout, stderr = io.StringIO(), io.StringIO()
    started = time.monotonic()
    code = bb().run_batch(jobs, out, total, per, fake, stdout=stdout, stderr=stderr,
                          parallel=parallel)
    return code, out, time.monotonic() - started, stdout.getvalue(), stderr.getvalue()


def report_order(out):
    text = (Path(out) / "report.md").read_text()
    return [m.group(1) for m in re.finditer(r"^- (job-\d+)\b", text, re.M)]


# ------------------------------------------------------------------------------- P1


def test_p1_four_one_second_jobs_overlap_and_give_four_rows(tmp_path):
    fake = Fake(default=lambda job, budget, f: rec_for(job, 1.0, 100))
    code, out, wall, _o, _e = run_parallel(tmp_path, jobs_n(4), 10000000, 1000000, fake, 4)
    assert code == 0
    assert fake.max_running == 4, "the four jobs never ran at the same time"
    assert wall < 2.5, "four one second jobs took %.2fs; serial is 4s" % wall
    assert sorted(r["id"] for r in rows(out)) == ["job-1", "job-2", "job-3", "job-4"]
    assert all(r["status"] == "passed" for r in rows(out))
    assert report_order(out) == ["job-1", "job-2", "job-3", "job-4"]


def test_p1_the_jobs_run_at_the_same_moment_not_merely_quickly(tmp_path):
    """A barrier of four only opens if all four workers are inside run_job together."""
    barrier = threading.Barrier(4, timeout=10)

    def meet(job, budget, fake):
        barrier.wait()
        return rec_for(job, 0.05, 100)

    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(4), 10000000, 1000000,
                                         Fake(default=meet), 4)
    assert code == 0
    assert [r["status"] for r in rows(out)] == ["passed"] * 4  # a broken barrier would be infra


def test_p1_rows_are_appended_in_finish_order_while_the_report_keeps_file_order(tmp_path):
    barrier = threading.Barrier(4, timeout=10)
    seen = {}

    def staggered(job, budget, fake):
        n = int(job["id"][-1])
        barrier.wait()
        time.sleep((5 - n) * 0.25)  # job-4 first at 0.25 s, job-1 last at 1.0 s
        if n == 1:  # the three earlier rows are already on disk, flushed, when the last job returns
            seen["rows_before_last"] = [r["id"] for r in rows(tmp_path / "out")]
        return rec_for(job, 0, 100)

    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(4), 10000000, 1000000,
                                         Fake(default=staggered), 4)
    assert code == 0
    assert [r["id"] for r in rows(out)] == ["job-4", "job-3", "job-2", "job-1"]
    assert seen["rows_before_last"] == ["job-4", "job-3", "job-2"]
    assert report_order(out) == ["job-1", "job-2", "job-3", "job-4"]
    passed, cost, _t = totals((out / "report.md").read_text())
    assert (passed, cost) == (4, 400)


def test_p1_parallel_one_runs_one_job_at_a_time_in_file_order(tmp_path):
    fake = Fake(default=lambda job, budget, f: rec_for(job, 0.05, 100))
    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(4), 10000000, 1000000, fake, 1)
    assert code == 0 and fake.max_running == 1
    assert [r["id"] for r in rows(out)] == ["job-1", "job-2", "job-3", "job-4"]


def test_p1_jobs_start_in_file_order_and_receive_the_per_job_budget(tmp_path):
    fake = Fake(default=lambda job, budget, f: rec_for(job, 0.2, 100))
    run_parallel(tmp_path, jobs_n(3), 10000000, 1500000, fake, 3)
    assert fake.started == ["job-1", "job-2", "job-3"]
    assert [b for _i, b in fake.calls] == [1500000] * 3


# ------------------------------------------------------------------------------- P2


def test_p2_a_total_that_fits_two_jobs_never_runs_three_and_all_jobs_finish(tmp_path):
    per, total = 1000000, 2000000
    fake = Fake(default=lambda job, budget, f: rec_for(job, 0.25, 100000))
    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(5), total, per, fake, 4)
    assert code == 0
    assert fake.max_running == 2, "expected exactly two at once, got %d" % fake.max_running
    assert sorted(fake.ids) == ["job-%d" % i for i in range(1, 6)]
    assert sum(r["cost_microusd"] for r in rows(out)) == 500000
    for job_id, running, finished_spend in fake.starts:
        assert finished_spend + running * per <= total, (job_id, running, finished_spend)
    # later jobs started after earlier ones finished, so their spend was already known
    assert any(spent > 0 for _i, _r, spent in fake.starts)
    assert all(b == per for _i, b in fake.calls)


def test_p2_a_job_that_cannot_fit_is_skipped_only_when_nothing_is_running(tmp_path):
    per, total = 1000000, 2500000
    fake = Fake(default=lambda job, budget, f: rec_for(job, 0.25, per))  # each spends its whole cap
    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(4), total, per, fake, 4)
    assert code == 4
    assert sorted(fake.ids) == ["job-1", "job-2"] and fake.max_running == 2
    assert sorted(r["id"] for r in rows(out)) == ["job-1", "job-2"]
    assert sum(r["cost_microusd"] for r in rows(out)) <= total
    report = (out / "report.md").read_text()
    assert re.search(r"^- job-3: skipped", report, re.M) and re.search(r"^- job-4: skipped", report, re.M)
    assert report_order(out) == ["job-1", "job-2", "job-3", "job-4"]


def test_p2_a_job_waits_for_a_slot_instead_of_being_skipped(tmp_path):
    """Three jobs, room for one at a time, cheap spend: all three run, one after another."""
    per, total = 1000000, 1500000
    fake = Fake(default=lambda job, budget, f: rec_for(job, 0.15, 10000))
    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(3), total, per, fake, 3)
    assert code == 0 and fake.max_running == 1
    assert [r["status"] for r in rows(out)] == ["passed"] * 3


def test_p2_resume_counts_earlier_spend_against_the_total_in_parallel_mode(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    old = {"id": "job-1", "status": "passed", "cost_microusd": 1500000, "darkbloom_microusd": 1500000,
           "claude_microusd": 0, "elapsed_ms": 1000}
    (out / "results.jsonl").write_text(json.dumps(old, sort_keys=True) + "\n")
    fake = Fake(default=lambda job, budget, f: rec_for(job, 0.1, 100))
    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(4), 3000000, 1000000, fake, 4, out=out)
    assert "job-1" not in fake.ids
    assert fake.max_running == 1  # 3.0 - 1.5 = 1.5 allows one reservation of 1.0, not two
    assert code == 0


# ------------------------------------------------------------------------------- P3


def blocker(job, budget, fake):
    """Runs until stop(job) is called, then reports a cancelled record that spent 500."""
    if fake.event(job["id"]).wait(20):
        return cancelled(job, 500)
    return rec_for(job, 0, 500)  # never stopped: the asserts below will say so


def leaker(kind, code):
    def behave(job, budget, fake):
        assert fake.wait_started(["job-1", "job-3"]), "the other jobs never started"
        if kind == "raise":
            raise BloomError(code)
        return rec_for(job, 0, 40, result="error", error=code,
                       exit_code=2 if code == "secret_detected" else 3)
    return behave


@pytest.mark.parametrize("kind,code,exit_code", [
    ("record", "secret_detected", 2), ("raise", "secret_detected", 2),
    ("record", "accounting_error", 3), ("raise", "accounting_error", 3),
])
def test_p3_a_leak_or_accounting_error_stops_running_jobs_and_starts_no_new_ones(
        tmp_path, kind, code, exit_code):
    fake = Fake({"job-1": blocker, "job-3": blocker, "job-2": leaker(kind, code)})
    got, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(5), 20000000, 1000000, fake, 3)
    assert got == exit_code
    assert sorted(fake.ids) == ["job-1", "job-2", "job-3"], "a job started after the stop"
    assert sorted(fake.stopped) == ["job-1", "job-3"]
    by_id = {r["id"]: r for r in rows(out)}
    for job_id in ("job-1", "job-3"):
        assert by_id[job_id]["status"] == "cancelled", by_id
        assert by_id[job_id]["cost_microusd"] == 500
    assert "job-2" in by_id
    assert (out / "report.md").is_file()
    passed, cost, _t = totals((out / "report.md").read_text())
    assert cost == sum(r["cost_microusd"] for r in rows(out)) >= 1000
    assert (out / "job-1" / "run.json").is_file() and (out / "job-3" / "run.json").is_file()


def test_p3_cancelled_spend_counts_and_a_rerun_runs_the_cancelled_jobs_again(tmp_path):
    fake = Fake({"job-1": blocker, "job-3": blocker, "job-2": leaker("record", "secret_detected")})
    run_parallel(tmp_path, jobs_n(3), 20000000, 1000000, fake, 3)
    again = Fake(default=lambda job, budget, f: rec_for(job, 0.05, 100))
    code, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(3), 20000000, 1000000, again, 3)
    assert sorted(again.ids) == ["job-1", "job-3"]  # job-2 has a finished row (ruling 70)
    statuses = [(r["id"], r["status"]) for r in rows(out)]
    assert statuses.count(("job-1", "cancelled")) == 1 and statuses.count(("job-1", "passed")) == 1


def test_p3_without_a_stop_attribute_running_jobs_are_waited_for_and_keep_their_result(tmp_path):
    def slow(job, budget, fake):
        time.sleep(0.6)
        return rec_for(job, 0, 500)

    fake = Fake({"job-1": slow, "job-3": slow, "job-2": leaker("record", "secret_detected")},
                stoppable=False)
    assert not hasattr(fake, "stop")
    got, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(5), 20000000, 1000000, fake, 3)
    assert got == 2
    assert sorted(fake.ids) == ["job-1", "job-2", "job-3"]
    by_id = {r["id"]: r for r in rows(out)}
    assert by_id["job-1"]["status"] == "passed" and by_id["job-3"]["status"] == "passed"


def test_p3_a_cancelled_record_from_a_job_that_was_not_asked_to_stop_ends_with_130(tmp_path):
    fake = Fake({"job-2": lambda job, budget, f: cancelled(job, 300)})
    got, out, _w, _o, _e = run_parallel(tmp_path, jobs_n(4), 20000000, 1000000, fake, 2)
    assert got == 130
    assert {r["id"]: r["status"] for r in rows(out)}["job-2"] == "cancelled"
    assert "job-4" not in fake.ids


# ------------------------------------------------------------------------------- P4


def start_p4(tmp_path, mode, work, out):
    return subprocess.Popen(
        [sys.executable, str(FIX / "p4_batch.py"), str(ROOT), str(out), str(work), mode],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(tmp_path))


def wait_for(predicate, seconds, proc=None):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        if proc is not None and proc.poll() is not None:
            return False
        time.sleep(0.02)
    return False


def read_lines(path):
    return sorted(Path(path).read_text().split()) if Path(path).exists() else []


def test_p4_a_real_sigint_during_a_parallel_batch_cancels_running_jobs_and_a_rerun_finishes(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    out = tmp_path / "out"
    proc = start_p4(tmp_path, "first", work, out)
    try:
        ready = wait_for(lambda: (work / "ready").exists(), 30, proc)
        assert ready, "the batch never ran three jobs at once: %r" % proc.communicate()[1]
        assert wait_for(lambda: out.joinpath("results.jsonl").exists()
                        and "job-1" in out.joinpath("results.jsonl").read_text(), 10, proc)
        time.sleep(0.2)
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130, stderr.decode()
    assert b"Traceback" not in stderr, stderr.decode()
    assert read_lines(work / "stopped.txt") == ["job-2", "job-3", "job-4"]
    got = {r["id"]: r for r in rows(out)}
    assert got["job-1"]["status"] == "passed"
    for job_id in ("job-2", "job-3", "job-4"):
        assert got[job_id]["status"] == "cancelled" and got[job_id]["cost_microusd"] == 700
    assert len(rows(out)) == 4
    report = (out / "report.md").read_text()
    assert report_order(out) == ["job-1", "job-2", "job-3", "job-4"]
    assert totals(report)[1] == 100 + 3 * 700
    # a rerun: only the jobs that did not finish run again
    (work / "ran.txt").unlink()
    rerun = start_p4(tmp_path, "rerun", work, out)
    _o, err = rerun.communicate(timeout=60)
    assert rerun.returncode == 0, err.decode()
    assert read_lines(work / "ran.txt") == ["job-2", "job-3", "job-4"]
    final = rows(out)
    assert [r["status"] for r in final].count("passed") == 4 and len(final) == 7


def e2e_world_env(w, **changes):
    return w.env(PYTHONPATH=str(ROOT), **changes)


def write_job_lines(path, specs):
    Path(path).write_text("".join(json.dumps(s) + "\n" for s in specs))
    return path


def test_p4_a_real_sigint_reaches_real_children_which_are_stopped_and_cleaned_up(make_world, tmp_path):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    slow = "sleep 61; exit 1"
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "s%d" % i, "task": TASK, "test": slow, "repo": str(w.repo)} for i in (1, 2, 3)])
    out = tmp_path / "batch-out"
    proc = subprocess.Popen(
        [sys.executable, "-m", "bloomcall", "batch", str(jobs), "--out", str(out), "--budget", "2",
         "--per-job-budget", "0.5", "--jobs", "2"],
        cwd=str(w.repo), env=e2e_world_env(w, ANTHROPIC_API_KEY=None),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        def two_running():
            return len([c for c in descendants().values() if "sleep 61" in c]) >= 2

        assert wait_for(two_running, 90, proc), \
            "two test commands never ran at once: %r" % (proc.poll(), proc.stderr.read() if proc.poll() is not None else b"")
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 130, stderr.decode()
    got = rows(out)
    assert sorted(r["id"] for r in got) == ["s1", "s2"]
    assert all(r["status"] == "cancelled" for r in got)
    assert (out / "report.md").is_file()
    assert not [c for c in descendants().values() if "sleep 61" in c]
    w.assert_no_leftovers()
    w.assert_checkout_untouched()


# ------------------------------------------------------------------------------- P5


BAD_COUNTS = ["0", "17", "x", "-1", "1.5", "", "100"]


def jobs_file(tmp_path):
    return write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "a", "task": "t", "test": "t", "repo": str(tmp_path)}])


def call_main(tmp_path, argv, monkeypatch=None, run_batch=None):
    mod = bb()
    captured = {}

    def fake_run_batch(*args, **kwargs):
        captured["args"], captured["kwargs"] = args, kwargs
        return 0

    old = mod.run_batch
    mod.run_batch = run_batch or fake_run_batch
    try:
        out, err = io.StringIO(), io.StringIO()
        env = {"HOME": str(tmp_path / "home"), "DARKBLOOM_API_KEY": D_KEY, "PATH": "/usr/bin:/bin"}
        code = cli().main(argv, cwd=tmp_path, env=env, stdout=out, stderr=err)
    finally:
        mod.run_batch = old
    return code, out.getvalue(), err.getvalue(), captured


@pytest.mark.parametrize("bad", BAD_COUNTS)
def test_p5_an_invalid_jobs_count_exits_2_before_anything_runs(tmp_path, bad):
    from bloomcall.contracts import ERRORS
    assert "invalid_jobs_count" in ERRORS and ERRORS["invalid_jobs_count"][0] == 2
    jobs = jobs_file(tmp_path)
    out = tmp_path / "out"
    code, _o, err, captured = call_main(
        tmp_path, ["batch", str(jobs), "--out", str(out), "--jobs", bad])
    assert code == 2, err
    assert err == "bloomcall: " + ERRORS["invalid_jobs_count"][1] + "\n"
    assert not captured and not out.exists()


@pytest.mark.parametrize("good", ["1", "2", "16"])
def test_p5_counts_from_1_to_16_reach_run_batch_as_parallel(tmp_path, good):
    jobs = jobs_file(tmp_path)
    for form in (["--jobs", good], ["--jobs=" + good]):
        code, _o, err, captured = call_main(
            tmp_path, ["batch", str(jobs), "--out", str(tmp_path / "out")] + form)
        assert code == 0, err
        assert captured["kwargs"].get("parallel", 1) == int(good), form


def test_p5_the_default_is_one_and_more_than_one_gives_run_job_a_stop(tmp_path):
    jobs = jobs_file(tmp_path)
    code, _o, err, captured = call_main(tmp_path, ["batch", str(jobs), "--out", str(tmp_path / "o1")])
    assert code == 0, err
    assert captured["kwargs"].get("parallel", 1) == 1
    code, _o, err, captured = call_main(
        tmp_path, ["batch", str(jobs), "--out", str(tmp_path / "o4"), "--jobs", "4"])
    assert code == 0, err
    assert captured["kwargs"]["parallel"] == 4
    run_job = captured["args"][4]
    assert callable(getattr(run_job, "stop", None)), "the parallel run_job has no stop(job)"


# ------------------------------------------------------------------------------- P6


def e2e_argv(jobs, out, *extra):
    return ["batch", str(jobs), "--out", str(out), "--budget", "1", "--per-job-budget", "0.5"] + list(extra)


@pytest.mark.parametrize("extra", [[], ["--jobs", "1"]], ids=["default", "explicit-1"])
def test_p6_jobs_1_and_the_default_keep_the_in_process_path(make_world, tmp_path, monkeypatch, extra):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    calls = []
    real = cli().execute

    def spy(*a, **kw):
        calls.append(threading.current_thread() is threading.main_thread())
        return real(*a, **kw)

    monkeypatch.setattr(cli(), "execute", spy)
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "a", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)},
        {"id": "b", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)}])
    code, stdout, stderr = w.run(e2e_argv(jobs, tmp_path / "out", *extra),
                                 env=w.env(ANTHROPIC_API_KEY=None))
    assert code == 0, (stdout, stderr)
    assert calls == [True, True], "each job runs through cli.execute in the batch process, serially"
    assert [r["id"] for r in rows(tmp_path / "out")] == ["a", "b"]


# ------------------------------------------------------------------------------- P7


def make_state(home):
    state = Path(home) / ".local" / "state" / "bloomcall"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(str(state), 0o700)
    return state


def repo_lock_path(state, repo):
    digest = hashlib.sha256(os.path.realpath(str(repo)).encode("utf-8")).hexdigest()
    return state / "locks" / (digest + ".lock")


def hold(path):
    Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def release(fd):
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def child_env(home):
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    return env


def test_p7_two_processes_on_one_repository_both_finish_and_leave_it_clean(tmp_path):
    repo = G.make_repo(tmp_path / "repo", REPO_FILES)
    before = G.checkout_state(repo)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    start = time.time() + 1.5
    procs = [subprocess.Popen(
        [sys.executable, str(FIX / "p7_cycles.py"), str(ROOT), str(repo),
         str(tmp_path / ("runs%d" % n)), str(start), "6"],
        env=child_env(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for n in (1, 2)]
    results = [p.communicate(timeout=120) for p in procs]
    for p, (o, e) in zip(procs, results):
        assert p.returncode == 0, e.decode()
        assert o.strip() == b"ok"
    listing = G.out(repo, "worktree", "list", "--porcelain")
    assert len([l for l in listing.splitlines() if l.startswith("worktree ")]) == 1, listing
    admin = repo / ".git" / "worktrees"
    assert not admin.exists() or not list(admin.glob("*"))
    assert G.checkout_state(repo) == before
    lock = repo_lock_path(home / ".local" / "state" / "bloomcall", repo)
    assert lock.is_file(), "no per-repository lock file at %s" % lock


@pytest.mark.parametrize("mode", ["create", "remove"])
def test_p7_worktree_create_and_remove_wait_for_the_repository_lock(tmp_path, mode):
    repo = G.make_repo(tmp_path / "repo", REPO_FILES)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    state = make_state(home)
    lock = repo_lock_path(state, repo)
    markers = tmp_path / "markers"
    markers.mkdir()
    fd = None
    proc = None
    try:
        if mode == "create":
            fd = hold(lock)
        proc = subprocess.Popen(
            [sys.executable, str(FIX / "p7_block.py"), str(ROOT), str(repo), str(tmp_path / "run"),
             str(markers), mode], env=child_env(home), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if mode == "remove":
            assert wait_for(lambda: (markers / "created").exists(), 30, proc), proc.communicate()[1]
            fd = hold(lock)
            (markers / "go").write_text("1")
        assert wait_for(lambda: (markers / "about").exists(), 30, proc), proc.communicate()[1]
        time.sleep(1.0)
        assert proc.poll() is None and not (markers / "done").exists(), \
            "worktree %s did not wait for the repository lock" % mode
        release(fd)
        fd = None
        _o, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err.decode()
        assert (markers / "done").exists()
    finally:
        if fd is not None:
            release(fd)
        if proc is not None and proc.poll() is None:
            proc.kill()


def test_p7_the_lock_is_per_repository_so_another_repository_is_not_held_up(tmp_path):
    one = G.make_repo(tmp_path / "one", REPO_FILES)
    two = G.make_repo(tmp_path / "two", REPO_FILES)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    state = make_state(home)
    assert repo_lock_path(state, one) != repo_lock_path(state, two)
    fd = hold(repo_lock_path(state, one))
    markers = tmp_path / "markers"
    markers.mkdir()
    try:
        proc = subprocess.Popen(
            [sys.executable, str(FIX / "p7_block.py"), str(ROOT), str(two), str(tmp_path / "run"),
             str(markers), "create"], env=child_env(home), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        _o, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err.decode()
        assert (markers / "done").exists()
        # and the lock for the second repository exists, proving the first run took a lock at all
        assert repo_lock_path(state, two).is_file()
    finally:
        release(fd)


# ------------------------------------------------------------------------------- P8


def run_gitdirs(home, count, rounds, extra_marker=None):
    start = time.time() + 1.0
    procs = []
    for n in range(count):
        argv = [sys.executable, str(FIX / "p8_gitdir.py"), str(ROOT), "-", str(start), str(rounds)]
        if extra_marker:
            argv.append(str(extra_marker))
        procs.append(subprocess.Popen(argv, env=child_env(home), stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE))
    return procs


def seed_messy_bin(home):
    state = make_state(home)
    target = state / "bin"
    target.mkdir(mode=0o700)
    (target / "pytest").write_text("#!/bin/sh\nexit 0\n")
    (target / "stale").write_text("x")
    os.symlink("/usr/bin/true", str(target / "git"))  # wrong target: must be rebuilt
    return state, target


@pytest.mark.parametrize("trial", [1, 2, 3])
@pytest.mark.macos_only
def test_p8_concurrent_rebuilds_end_with_exactly_one_git_entry_and_no_failures(tmp_path, trial):
    from bloomcall.sandbox import developer_bin
    devbin = developer_bin()
    assert devbin, "this test needs the developer directory's git"
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    state, target = seed_messy_bin(home)
    procs = run_gitdirs(home, 6, 25)
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err.decode()
        assert out.decode().strip() == str(target)
    assert sorted(os.listdir(str(target))) == ["git"]
    assert os.path.islink(str(target / "git"))
    assert os.readlink(str(target / "git")) == os.path.join(devbin, "git")
    assert (state / "bin.lock").is_file(), "the git directory is not rebuilt under <state>/bin.lock"
    assert not (target / "bin.lock").exists()


@pytest.mark.macos_only
def test_p8_a_run_waits_while_another_process_holds_bin_lock(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    state, target = seed_messy_bin(home)
    marker = tmp_path / "about"
    fd = hold(state / "bin.lock")
    proc = None
    try:
        proc = run_gitdirs(home, 1, 1, extra_marker=marker)[0]
        assert wait_for(lambda: marker.exists(), 30, proc), proc.communicate()[1]
        time.sleep(1.0)
        assert proc.poll() is None, "_real_git_dir did not wait for bin.lock"
        assert sorted(os.listdir(str(target))) == ["git", "pytest", "stale"], \
            "it rebuilt the directory while the lock was held"
        release(fd)
        fd = None
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err.decode()
        assert sorted(os.listdir(str(target))) == ["git"]
    finally:
        if fd is not None:
            release(fd)
        if proc is not None and proc.poll() is None:
            proc.kill()


# ------------------------------------------------------------------------------- P9


def all_blobs(*roots, streams=()):
    blobs = [s.encode() for s in streams]
    for root in roots:
        for dirpath, _dirs, files in os.walk(str(root)):
            for name in files:
                p = os.path.join(dirpath, name)
                if os.path.islink(p):
                    continue
                try:
                    blobs.append(open(p, "rb").read())
                except OSError:
                    continue
    return blobs


def test_p9_darkbloom_only_parallel_batch_runs_children_and_leaks_no_key(make_world, tmp_path, monkeypatch):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    in_process = []
    monkeypatch.setattr(cli(), "execute", lambda *a, **kw: in_process.append(1))
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "j%d" % i, "task": TASK, "test": TEST_CMD, "repo": str(w.repo)} for i in (1, 2, 3)])
    out = tmp_path / "out"
    code, stdout, stderr = w.run(e2e_argv(jobs, out, "--jobs", "3"),
                                 env=e2e_world_env(w, ANTHROPIC_API_KEY=None))
    assert code == 0, (stdout, stderr)
    assert in_process == [], "with --jobs 3 each job must run as a child process"
    assert [r["status"] for r in sorted(rows(out), key=lambda r: r["id"])] == ["passed"] * 3
    assert len(w.provider.chat_requests) == 3
    assert report_order_ids(out) == ["j1", "j2", "j3"]
    blobs = all_blobs(out, w.home, streams=(stdout, stderr))
    assert len(blobs) > 10
    for key in (D_KEY, C_KEY):
        assert not any(key.encode() in b for b in blobs)
    w.assert_checkout_untouched()


def report_order_ids(out):
    text = (Path(out) / "report.md").read_text()
    return [m.group(1) for m in re.finditer(r"^- (j\d+)\b", text, re.M)]


def test_p9_cascade_parallel_batch_leaks_neither_key(make_world, tmp_path):
    w = make_world(d={"edits": {"calc.py": STILL_WRONG}, "requests": 2},
                   c={"edits": {"calc.py": FIXED}, "cost": 0.004})
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "j%d" % i, "task": TASK, "test": TEST_CMD, "repo": str(w.repo)} for i in (1, 2)])
    out = tmp_path / "out"
    code, stdout, stderr = w.run(e2e_argv(jobs, out, "--jobs", "2"), env=e2e_world_env(w))
    assert code == 0, (stdout, stderr)
    assert sorted(r["id"] for r in rows(out)) == ["j1", "j2"]
    assert all(r["status"] == "passed" for r in rows(out))
    blobs = all_blobs(out, w.home, streams=(stdout, stderr))
    for key in (D_KEY, C_KEY):
        assert not any(key.encode() in b for b in blobs), key
    assert w.control.leaks == []


def test_p9_a_key_in_a_job_stops_the_parallel_batch_and_appears_nowhere(make_world, tmp_path):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "first", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)},
        {"id": "leak", "task": "use " + D_KEY, "test": TEST_CMD, "repo": str(w.repo)},
        {"id": "never", "task": TASK, "test": TEST_CMD, "repo": str(w.repo)},
    ])
    out = tmp_path / "out"
    code, stdout, stderr = w.run(e2e_argv(jobs, out, "--jobs", "2"),
                                 env=e2e_world_env(w, ANTHROPIC_API_KEY=None))
    assert code == 2, (stdout, stderr)
    assert "never" not in [p.name for p in out.iterdir()]
    assert (out / "report.md").is_file()
    blobs = all_blobs(out, w.home, streams=(stdout, stderr))
    assert len(blobs) > 4
    assert not any(D_KEY.encode() in b for b in blobs)
    w.assert_checkout_untouched()
