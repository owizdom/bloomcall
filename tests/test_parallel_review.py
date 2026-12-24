"""Regression tests for the Opus review of parallel jobs (RULINGS 86 to 89).

86: the child runs as `python -I -c`, so the job's repository cannot shadow stdlib modules.
87: a relative HEARTH_API_KEY_FILE is made absolute against the batch's cwd before children start.
88: a child that exits 2 with no Record line is `refused` at zero spend; other exits stay `infra`.
89: a job stopped after admission but before its child existed gets no row, so a rerun runs it.
"""
import io
import json
import os
import subprocess
import sys
from pathlib import Path

from tests.test_batch import rows
from tests.test_parallel_jobs import (  # noqa: F401  (make_world is a fixture)
    Fake, bb, cli, jobs_n, rec_for, run_parallel, write_job_lines, e2e_argv, e2e_world_env,
    all_blobs, report_order_ids,
)
from tests.test_integration import (  # noqa: F401
    C_KEY, D_KEY, FIXED, G, TASK, make_world,
)

PLAIN_TEST = ("PYTHONDONTWRITEBYTECODE=1 python3 -I -c "
              "\"import sys; sys.path.insert(0, '.'); import calc; assert calc.add(2, 3) == 5\"")


def read_rows(out):
    path = Path(out) / "results.jsonl"
    return rows(out) if path.exists() else []


def run_main(argv, cwd, env):
    out, err = io.StringIO(), io.StringIO()
    code = cli().main(list(argv), cwd=Path(cwd), env=env, stdout=out, stderr=err, services=None)
    return code, out.getvalue(), err.getvalue()


# ------------------------------------------------------------------------------ ruling 86


def test_r86_child_runs_isolated_and_the_repository_cannot_shadow_stdlib(make_world, tmp_path, monkeypatch):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    markers = tmp_path / "markers"
    markers.mkdir()
    body = "open(%r, 'w').write('imported')\n"
    (w.repo / "secrets.py").write_text(body % str(markers / "secrets"))
    (w.repo / "json.py").write_text(body % str(markers / "json"))
    (w.repo / "http").mkdir()
    (w.repo / "http" / "__init__.py").write_text(body % str(markers / "http"))
    G.git(w.repo, "add", "-A")
    G.git(w.repo, "commit", "-q", "-m", "shadows")
    w.before = G.checkout_state(w.repo)

    spawned = []
    real_popen = subprocess.Popen

    def spy(argv, *a, **kw):
        if isinstance(argv, (list, tuple)) and "-c" in argv and any(
                isinstance(x, str) and "bloomcall.cli" in x for x in argv):
            spawned.append(list(argv))
        return real_popen(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", spy)
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "j%d" % i, "task": TASK, "test": PLAIN_TEST, "repo": str(w.repo)} for i in (1, 2)])
    out = tmp_path / "out"
    code, stdout, stderr = w.run(e2e_argv(jobs, out, "--jobs", "2"),
                                 env=e2e_world_env(w, ANTHROPIC_API_KEY=None))
    assert spawned, "no child process was started"
    for argv in spawned:
        assert "-I" in argv[1:argv.index("-c")], argv
    assert sorted(os.listdir(str(markers))) == [], "the repository's modules were imported"
    assert code == 0, (stdout, stderr)
    assert [r["status"] for r in sorted(rows(out), key=lambda r: r["id"])] == ["passed", "passed"]


# ------------------------------------------------------------------------------ ruling 87


def test_r87_a_relative_key_file_works_in_children_and_the_key_stays_out_of_output(
        make_world, tmp_path, monkeypatch):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    bcwd = tmp_path / "batchcwd"
    bcwd.mkdir()
    keyfile = bcwd / "key.txt"
    keyfile.write_text(D_KEY + "\n")
    keyfile.chmod(0o600)
    monkeypatch.chdir(bcwd)
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "j%d" % i, "task": TASK, "test": PLAIN_TEST, "repo": str(w.repo)} for i in (1, 2)])
    env = e2e_world_env(w, DARKBLOOM_API_KEY=None, ANTHROPIC_API_KEY=None,
                        HEARTH_API_KEY_FILE="key.txt")
    results = {}
    streams = []
    for n in (1, 2):
        out = tmp_path / ("out%d" % n)
        code, stdout, stderr = run_main(e2e_argv(jobs, out, "--jobs", str(n)), bcwd, env)
        streams += [stdout, stderr]
        results[n] = (code, [(r["id"], r["status"]) for r in sorted(rows(out), key=lambda r: r["id"])])
    assert results[1] == (0, [("j1", "passed"), ("j2", "passed")])
    assert results[2] == results[1], "relative key file: --jobs 2 differs from --jobs 1"
    blobs = all_blobs(tmp_path / "out1", tmp_path / "out2", w.home, streams=streams)
    assert len(blobs) > 4
    assert not any(D_KEY.encode() in b for b in blobs)


# ------------------------------------------------------------------------------ ruling 88


def test_r88_a_dirty_repository_is_refused_at_zero_spend_under_jobs_2_as_under_jobs_1(
        make_world, tmp_path):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    (w.repo / "README.md").write_text("uncommitted change\n")
    jobs = write_job_lines(tmp_path / "jobs.jsonl", [
        {"id": "j%d" % i, "task": TASK, "test": PLAIN_TEST, "repo": str(w.repo)} for i in (1, 2)])
    got = {}
    for n in (1, 2):
        out = tmp_path / ("out%d" % n)
        w.run(e2e_argv(jobs, out, "--jobs", str(n)), env=e2e_world_env(w, ANTHROPIC_API_KEY=None))
        got[n] = [(r["id"], r["status"], r["cost_microusd"])
                  for r in sorted(rows(out), key=lambda r: r["id"])]
    assert got[1] == [("j1", "refused", 0), ("j2", "refused", 0)]
    assert got[2] == got[1]
    assert w.provider.chat_requests == []


class StubProc(object):
    def __init__(self, returncode):
        self.pid = 2 ** 22 - 3
        self.returncode = returncode

    def communicate(self):
        return b"", b""

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


def stub_runner(monkeypatch, tmp_path, returncode, mode="darkbloom_only", check=None):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: StubProc(returncode))
    env = {"HOME": str(tmp_path / "home"), "PATH": "/usr/bin:/bin"}
    return cli()._ChildRunner(env, mode, check or (lambda job, budget: None))


def one_job(tmp_path):
    return [{"id": "job-1", "task": "t", "test": "t", "repo": str(tmp_path)}]


def test_r88_a_child_exiting_2_without_a_record_is_refused_at_zero_spend(monkeypatch, tmp_path):
    runner = stub_runner(monkeypatch, tmp_path, 2)
    code, out, _t, _o, _e = run_parallel(tmp_path, one_job(tmp_path), 5000000, 500000, runner, 2)
    got = rows(out)
    assert [(r["id"], r["status"], r["cost_microusd"]) for r in got] == [("job-1", "refused", 0)]


def test_r88_a_child_exiting_otherwise_without_a_record_is_infra_at_the_full_budget(
        monkeypatch, tmp_path):
    runner = stub_runner(monkeypatch, tmp_path, 1)
    code, out, _t, _o, _e = run_parallel(tmp_path, one_job(tmp_path), 5000000, 500000, runner, 2)
    got = rows(out)
    assert [(r["id"], r["status"], r["cost_microusd"]) for r in got] == [("job-1", "infra", 500000)]


# ------------------------------------------------------------------------------ ruling 89


def test_r89_a_job_stopped_between_admission_and_spawn_gets_no_row_and_reruns(monkeypatch, tmp_path):
    holder = {}
    spawned = []

    def check(job, budget):
        holder["runner"].stop(job)  # the stop lands after admission, before the child exists

    runner = stub_runner(monkeypatch, tmp_path, 0, check=check)
    holder["runner"] = runner
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **kw: spawned.append(a) or StubProc(0))
    jobs = one_job(tmp_path)
    out = tmp_path / "out"
    run_parallel(tmp_path, jobs, 5000000, 500000, runner, 2, out=out)
    assert spawned == [], "a child was started for a stopped job"
    assert [r["id"] for r in read_rows(out)] == [], "a stopped, never started job got a row"

    fake = Fake()
    run_parallel(tmp_path, jobs, 5000000, 500000, fake, 2, out=out)
    assert fake.ids == ["job-1"], "the rerun did not run the job"
    assert [r["id"] for r in read_rows(out)] == ["job-1"]
