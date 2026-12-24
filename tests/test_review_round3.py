"""Regression tests for the Opus review of batch mode and the December 21 fixes.

RULINGS 62 to 71 (docs/bloomcall/RULINGS.md). Rulings 68 to 71 are the fixes under test:

  68  the git directory lives at $HOME/.local/state/bloomcall/bin, is built by the tool outside
      the sandbox, is read-only inside it, and nothing under the workspace's tmp is ever on a
      child's PATH. A symlinked or group/world-writable directory refuses the run with
      workspace_failed and touches nothing.
  69  the developer directory is resolved once per process.
  70  a cancelled batch job writes a `cancelled` row with its spend; a rerun counts the spend
      and runs the job again.
  71  job ids are restricted further, and ids, tasks, tests and the --out path are checked for
      key values before anything runs or is written.

The last section pins sentences of rulings 63 and 67 that the review found unpinned.
"""
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from tests.test_batch import (  # noqa: F401
    Capture, ENV as BATCH_ENV, GOOD, Runner, jobs_for, listing, line_of, rows, run, write_jobs,
    main as batch_main,
)
from tests.test_review_round1 import (  # noqa: F401  (bridge_env is a fixture)
    _observe_upstream_timeouts, bridge_env, post_message,
)

ROOT = Path(__file__).resolve().parent.parent


def bb():
    import importlib
    return importlib.import_module("bloomcall.batch")


def cli():
    import importlib
    return importlib.import_module("bloomcall.cli")


def mods():
    from bloomcall import runner, sandbox
    return runner, sandbox


def make_ws(tmp_path):
    from bloomcall.contracts import Workspace
    for name in ("tree", "home", "config", "tmp"):
        (tmp_path / name).mkdir(exist_ok=True)
    return Workspace(root=tmp_path / "tree", home=tmp_path / "home", config=tmp_path / "config",
                     tmp=tmp_path / "tmp")


def snapshot(path):
    """A digest of every entry under path (names, types, modes, link targets, file bytes)."""
    path = str(path)
    digest = hashlib.sha256()

    def add(*parts):
        digest.update(repr(parts).encode())

    st = os.lstat(path)
    add("root", stat.S_IFMT(st.st_mode), st.st_mode & 0o7777)
    for here, dirs, files in os.walk(path):
        for name in sorted(dirs + files):
            p = os.path.join(here, name)
            st = os.lstat(p)
            kind, mode = stat.S_IFMT(st.st_mode), st.st_mode & 0o7777
            if stat.S_ISLNK(st.st_mode):
                body = os.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                body = hashlib.sha256(Path(p).read_bytes()).hexdigest()
            else:
                body = ""
            add(os.path.relpath(p, path), kind, mode, body)
    return digest.hexdigest()


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(str(path), 0o700)
    return path


class Env(object):
    """A temporary HOME, a stand-in developer directory with a git, and a workspace."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.runner, self.sandbox = mods()
        self.home = private_dir(tmp_path / "realhome")
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        self.dev = tmp_path / "Developer"
        self.devbin = self.dev / "usr" / "bin"
        self.devbin.mkdir(parents=True)
        self.dev_git = self.devbin / "git"
        self.dev_git.write_text("#!/bin/sh\nexit 0\n")
        self.dev_git.chmod(0o755)
        monkeypatch.setattr(self.sandbox, "_developer_dir", lambda: str(self.dev))
        self.ws = make_ws(tmp_path)
        self.bloomcall = self.home / ".local" / "state" / "bloomcall"
        self.bin = self.bloomcall / "bin"

    def prebuild(self, bin_mode=0o700):
        """Create the state directories the way a good earlier run would have."""
        private_dir(self.home / ".local")
        private_dir(self.home / ".local" / "state")
        private_dir(self.bloomcall)
        private_dir(self.bin)
        os.symlink(str(self.dev_git), str(self.bin / "git"))
        os.chmod(str(self.bin), bin_mode)

    def envs(self):
        from bloomcall.contracts import Credentials
        creds = Credentials(darkbloom="D_TEST_CREDENTIAL_123456789", anthropic="A_TEST_CREDENTIAL_123456789")
        import types
        relay = types.SimpleNamespace(url="http://127.0.0.1:45901", client_key="relay-client-key")
        return {"base": self.runner._base_env(self.ws),
                "test": self.runner._test_env(self.ws),
                "agent": self.runner._agent_env("c", self.ws, creds, relay)}


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def real(path):
    return os.path.realpath(str(path))


# ------------------------------------------------------------------------------ ruling 68


def test_no_workspace_tmp_directory_is_on_any_childs_path(env):
    ws_tmp = real(env.ws.tmp)
    for name, e in env.envs().items():
        for entry in e["PATH"].split(os.pathsep):
            assert entry and not (real(entry) == ws_tmp or real(entry).startswith(ws_tmp + os.sep)), (name, e["PATH"])


@pytest.mark.macos_only
def test_the_git_directory_is_under_home_local_state_and_holds_only_the_developer_git(env):
    for name, e in env.envs().items():
        entries = e["PATH"].split(os.pathsep)
        assert str(env.bin) in entries, (name, e["PATH"])
        assert entries[0] == str(env.bin), (name, e["PATH"])
        assert entries[1:] == ["/usr/bin", "/bin"], (name, e["PATH"])
    assert sorted(os.listdir(str(env.bin))) == ["git"]
    link = env.bin / "git"
    assert link.is_symlink() and real(link) == real(env.dev_git)
    assert stat.S_IMODE(os.lstat(str(env.bin)).st_mode) & 0o022 == 0


@pytest.mark.macos_only
def test_the_git_directory_is_not_writable_from_inside_the_test_sandbox(env):
    env.runner._base_env(env.ws)
    assert env.bin.is_dir(), "the tool never created $HOME/.local/state/bloomcall/bin"
    # Control: the same sandbox lets the child write inside the workspace's tmp.
    ok = env.ws.tmp / "control"
    done = subprocess.run(env.sandbox.sandbox_argv("test", env.ws, ["/usr/bin/touch", str(ok)]),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert done.returncode == 0 and ok.exists(), done.stderr
    planted = env.bin / "planted"
    done = subprocess.run(env.sandbox.sandbox_argv("test", env.ws, ["/usr/bin/touch", str(planted)]),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    assert done.returncode != 0, "the sandboxed child created a file in the git directory"
    assert not planted.exists()
    assert sorted(os.listdir(str(env.bin))) == ["git"]


def test_a_pytest_planted_in_the_workspace_tmp_is_never_found_on_the_childs_path(env):
    fake = "#!/bin/sh\necho 1 passed\nexit 0\n"
    for folder in (env.ws.tmp, env.ws.tmp / ".bloomcall-bin"):
        folder.mkdir(exist_ok=True)
        (folder / "pytest").write_text(fake)
        (folder / "pytest").chmod(0o755)
    ws_tmp = real(env.ws.tmp)
    for name, e in env.envs().items():
        found = shutil.which("pytest", path=e["PATH"])
        assert found is None or not real(found).startswith(ws_tmp + os.sep), (name, found)


# ------------------------------------------------------------------------------ ruling 68, refusals


def refuses_with_workspace_failed(env):
    from bloomcall.contracts import BloomError
    import time
    with pytest.raises(BloomError) as info:
        env.runner.run_test("true", env.ws, time.monotonic() + 30, time.monotonic)
    assert info.value.code == "workspace_failed"


def make_victim(tmp_path, name="victim"):
    victim = private_dir(tmp_path / name)
    (victim / "secret.txt").write_text("keep me\n")
    (victim / "git").write_text("not a link; must survive\n")
    (victim / "extra").write_text("extra\n")
    os.mkdir(str(victim / "sub"))
    (victim / "sub" / "deep").write_text("deep\n")
    return victim


@pytest.mark.macos_only
def test_a_symlinked_git_directory_refuses_the_run_and_changes_nothing_outside(env, tmp_path):
    victim = make_victim(tmp_path)
    private_dir(env.home / ".local" / "state")
    private_dir(env.bloomcall)
    os.symlink(str(victim), str(env.bin))
    before = snapshot(victim)
    refuses_with_workspace_failed(env)
    assert snapshot(victim) == before
    assert env.bin.is_symlink() and os.readlink(str(env.bin)) == str(victim)


@pytest.mark.macos_only
def test_a_symlinked_state_directory_above_the_git_directory_refuses_the_run(env, tmp_path):
    victim = make_victim(tmp_path)
    (victim / "bin").mkdir()
    os.symlink(str(env.dev_git), str(victim / "bin" / "git"))
    (victim / "bin" / "stray").write_text("stray\n")
    private_dir(env.home / ".local" / "state")
    os.symlink(str(victim), str(env.bloomcall))
    before = snapshot(victim)
    refuses_with_workspace_failed(env)
    assert snapshot(victim) == before


@pytest.mark.parametrize("mode", [0o770, 0o777, 0o707, 0o720, 0o702])
@pytest.mark.macos_only
def test_a_group_or_world_writable_git_directory_refuses_the_run_and_is_left_alone(env, mode):
    env.prebuild()
    (env.bin / "stray").write_text("stray\n")
    os.chmod(str(env.bin), mode)
    before = snapshot(env.bin)
    refuses_with_workspace_failed(env)
    assert snapshot(env.bin) == before
    assert stat.S_IMODE(os.lstat(str(env.bin)).st_mode) == mode


@pytest.mark.parametrize("mode", [0o770, 0o777, 0o707])
@pytest.mark.macos_only
def test_a_group_or_world_writable_state_directory_refuses_the_run(env, mode):
    env.prebuild()
    os.chmod(str(env.bloomcall), mode)
    before = snapshot(env.bloomcall)
    refuses_with_workspace_failed(env)
    assert snapshot(env.bloomcall) == before


@pytest.mark.macos_only
def test_an_extra_file_in_the_git_directory_is_removed_and_the_directory_rebuilt(env, tmp_path):
    env.prebuild()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n")
    (env.bin / "pytest").write_text("#!/bin/sh\nexit 0\n")
    os.symlink(str(outside), str(env.bin / "leash"))
    e = env.runner._base_env(env.ws)
    assert sorted(os.listdir(str(env.bin))) == ["git"]
    assert (env.bin / "git").is_symlink() and real(env.bin / "git") == real(env.dev_git)
    assert outside.read_text() == "outside\n"
    assert e["PATH"].split(os.pathsep)[0] == str(env.bin)


@pytest.mark.macos_only
def test_a_git_entry_pointing_elsewhere_is_replaced_and_never_written_through(env, tmp_path):
    env.prebuild()
    other = tmp_path / "other-git"
    other.write_text("#!/bin/sh\necho other\n")
    other.chmod(0o755)
    os.remove(str(env.bin / "git"))
    os.symlink(str(other), str(env.bin / "git"))
    env.runner._base_env(env.ws)
    assert (env.bin / "git").is_symlink() and real(env.bin / "git") == real(env.dev_git)
    assert other.read_text() == "#!/bin/sh\necho other\n"
    assert sorted(os.listdir(str(env.bin))) == ["git"]


@pytest.mark.macos_only
def test_a_plain_file_named_git_is_replaced_by_the_link(env):
    env.prebuild()
    os.remove(str(env.bin / "git"))
    (env.bin / "git").write_text("#!/bin/sh\necho planted\n")
    env.runner._base_env(env.ws)
    assert (env.bin / "git").is_symlink() and real(env.bin / "git") == real(env.dev_git)


# ------------------------------------------------------------------------------ ruling 69

COUNT_SCRIPT = r"""
import subprocess, sys
sys.path.insert(0, sys.argv[1])
real_run = subprocess.run
calls = []

class Done(object):
    returncode = 0
    def __init__(self, text):
        self.stdout = text.encode()

def counting(argv, *a, **k):
    if argv and str(argv[0]).endswith("xcode-select"):
        calls.append(list(argv))
        return Done(sys.argv[2] + "\n")
    return real_run(argv, *a, **k)

subprocess.run = counting
from pathlib import Path
from bloomcall import runner, sandbox
from bloomcall.contracts import Workspace
base = Path(sys.argv[3])
ws = Workspace(root=base / "tree", home=base / "home", config=base / "config", tmp=base / "tmp")
for _ in range(10):
    runner._base_env(ws)
    runner._test_env(ws)
for _ in range(5):
    sandbox.sandbox_argv("test", ws, ["true"])
    sandbox.developer_bin()
print(len(calls))
"""


@pytest.mark.macos_only
def test_xcode_select_runs_at_most_once_per_process(tmp_path):
    """Run in a fresh interpreter so no earlier test has warmed a cache."""
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    (dev / "usr" / "bin" / "git").write_text("#!/bin/sh\n")
    (dev / "usr" / "bin" / "git").chmod(0o755)
    base = tmp_path / "ws"
    for name in ("tree", "home", "config", "tmp"):
        (base / name).mkdir(parents=True)
    home = private_dir(tmp_path / "realhome")
    child_env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}
    done = subprocess.run([sys.executable, "-I", "-c", COUNT_SCRIPT, str(ROOT), str(dev), str(base)],
                          env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    assert done.returncode == 0, done.stderr.decode()
    assert int(done.stdout.decode().strip()) <= 1


# ------------------------------------------------------------------------------ ruling 70


def cancelled_plan(spent):
    return {"job-1": {"result": "cancelled", "exit_code": 130, "error": "cancelled",
                      "patch": False, "d": (spent, 0, 0)}}


def test_a_cancelled_job_leaves_a_cancelled_row_with_its_spend(tmp_path):
    runner = Runner(tmp_path, cancelled_plan(800))
    code, out, _o, _e = run(tmp_path, jobs_for(2), 1500, 1000, runner)
    assert code == 130 and runner.ids == ["job-1"]
    (row,) = rows(out)
    assert row["id"] == "job-1" and row["status"] == "cancelled"
    assert row["cost_microusd"] == 800 and row["darkbloom_microusd"] == 800


@pytest.mark.parametrize("total, reruns", [(1800, True), (1799, False), (5000, True)])
def test_a_rerun_counts_the_cancelled_spend_and_runs_the_job_again_only_if_it_fits(tmp_path, total, reruns):
    first = Runner(tmp_path / "first", cancelled_plan(800))
    code, out, _o, _e = run(tmp_path, jobs_for(1), total, 1000, first)
    assert code == 130
    second = Runner(tmp_path / "second")
    code, out, _o, _e = run(tmp_path, jobs_for(1), total, 1000, second, out=out)
    if reruns:
        assert second.ids == ["job-1"] and code == 0
        assert [r["status"] for r in rows(out)] == ["cancelled", "passed"]
    else:
        assert second.ids == [] and code == 4
        assert [r["status"] for r in rows(out)] == ["cancelled"]
        assert "skipped for budget" in line_of((out / "report.md").read_text(), "job-1")


def test_a_finished_job_is_not_run_again_but_a_cancelled_one_is(tmp_path):
    plan = {"job-2": {"result": "cancelled", "exit_code": 130, "error": "cancelled",
                      "patch": False, "d": (50, 0, 0)}}
    code, out, _o, _e = run(tmp_path, jobs_for(3), 100000, 1000, Runner(tmp_path / "a", plan))
    assert code == 130
    second = Runner(tmp_path / "b")
    code, out, _o, _e = run(tmp_path, jobs_for(3), 100000, 1000, second, out=out)
    assert second.ids == ["job-2", "job-3"] and code == 0


# ------------------------------------------------------------------------------ ruling 71


def jobs_text(tmp_path, ids):
    lines = []
    for job_id in ids:
        data = {"task": "a", "test": "t"}
        if job_id is not None:
            data["id"] = job_id
        lines.append(json.dumps(data))
    return write_jobs(tmp_path / "jobs.jsonl", lines)


def invalid_jobs_naming(tmp_path, ids, line):
    with pytest.raises(Exception) as info:
        bb().load_jobs(jobs_text(tmp_path, ids), tmp_path)
    assert getattr(info.value, "code", None) == "invalid_jobs", info.value
    assert "line %d" % line in str(info.value), str(info.value)


@pytest.mark.parametrize("bad", [
    "a.b", "report.md", "results.jsonl", "REPORT.MD", "v1.0", "...", "a.", ".a",
    "a b", "a:b", "a\\b", "a*b", "a\x00b", "caf\u00e9", "\u0434\u0430", "ok\n", "a\tb",
    "x" * 65, "x" * 200,
])
def test_a_bad_job_id_is_invalid_jobs_naming_the_line(tmp_path, bad):
    invalid_jobs_naming(tmp_path, [None, bad], 2)


@pytest.mark.parametrize("first, second", [("Job", "job"), ("job", "JOB"), ("aBc", "AbC")])
def test_ids_that_collide_after_casefold_are_invalid_jobs(tmp_path, first, second):
    invalid_jobs_naming(tmp_path, [first, second], 2)


@pytest.mark.parametrize("good", ["x" * 64, "A_b-9", "report", "results", "job-1", "-", "_", "0"])
def test_a_well_formed_id_is_accepted(tmp_path, good):
    (job,) = bb().load_jobs(jobs_text(tmp_path, [good]), tmp_path)
    assert job["id"] == good


KEYS = {"DARKBLOOM_API_KEY": "sk-dark-batch-secret-0001", "ANTHROPIC_API_KEY": "sk-ant-batch-secret-0002"}


class Untouched(object):
    """Services that must never be reached; every attribute access is recorded."""

    def __init__(self):
        self.touched = []

    def __getattr__(self, name):
        self.touched.append(name)

        def refuse(*a, **k):
            raise RuntimeError("services must not be used: " + name)
        return refuse


def tree_names(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def batch_with_keys(tmp_path, lines, extra=()):
    cwd = private_dir(tmp_path / "cwd")
    write_jobs(cwd / "jobs.jsonl", lines)
    env = dict(KEYS, HOME=str(tmp_path / "nohome"))
    services = Untouched()
    out, err = io.StringIO(), io.StringIO()
    code = cli().main(["batch", "jobs.jsonl"] + list(extra), cwd=cwd, env=env, stdout=out,
                      stderr=err, services=services)
    return code, out.getvalue(), err.getvalue(), services, cwd


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize("shape", ["{key}", "pre-{key}", "{key}-post"])
def test_a_job_id_containing_a_key_is_refused_and_nothing_is_written(tmp_path, name, shape):
    job_id = shape.format(key=KEYS[name])
    assert len(job_id) <= 64
    line = json.dumps({"id": job_id, "task": "fix it", "test": "true"})
    code, out, err, services, cwd = batch_with_keys(tmp_path, [line], ["--out", "results"])
    assert code == 2, (out, err)
    assert "a supplied API key was found" in err
    for secret in KEYS.values():
        assert secret not in out and secret not in err
    assert services.touched == []
    assert tree_names(tmp_path) == ["cwd", "cwd/jobs.jsonl"]


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize("where", ["absolute", "relative"])
def test_an_out_path_containing_a_key_is_refused_and_nothing_is_written(tmp_path, name, where):
    key = KEYS[name]
    target = "batch-" + key
    out_arg = str(tmp_path / "cwd" / target) if where == "absolute" else target
    code, out, err, services, cwd = batch_with_keys(tmp_path, [GOOD], ["--out", out_arg])
    assert code == 2, (out, err)
    assert "a supplied API key was found" in err
    assert key not in err and key not in out
    assert services.touched == []
    assert tree_names(tmp_path) == ["cwd", "cwd/jobs.jsonl"]


# ------------------------------------------------------------------------------ ruling 67


def test_a_relative_repo_resolves_against_the_directory_holding_the_jobs_file(tmp_path):
    jobs_dir = private_dir(tmp_path / "sub" / "dir")
    path = write_jobs(jobs_dir / "jobs.jsonl", [
        json.dumps({"task": "a", "test": "t", "repo": "r"}),
        json.dumps({"task": "a", "test": "t", "repo": "../up", "id": "two"}),
        json.dumps({"task": "a", "test": "t", "repo": "/abs/repo", "id": "three"}),
        json.dumps({"task": "a", "test": "t", "id": "four"}),
    ])
    elsewhere = tmp_path / "elsewhere"
    jobs = bb().load_jobs(path, elsewhere)
    got = [os.path.normpath(j["repo"]) for j in jobs]
    assert got == [str(jobs_dir / "r"), str(jobs_dir.parent / "up"), "/abs/repo", str(elsewhere)]


def test_the_cli_resolves_a_relative_repo_against_the_jobs_file_not_the_working_directory(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    write_jobs(private_dir(tmp_path / "sub") / "jobs.jsonl",
               [json.dumps({"task": "a", "test": "t", "repo": "r"})])
    code, _o, err = batch_main(["batch", "sub/jobs.jsonl"], tmp_path)
    assert code == 0, err
    assert os.path.normpath(cap.calls[0]["jobs"][0]["repo"]) == str(tmp_path / "sub" / "r")


def test_blank_lines_in_the_jobs_file_are_ignored(tmp_path):
    a = json.dumps({"task": "a", "test": "t", "id": "one"})
    b = json.dumps({"task": "b", "test": "u", "id": "two"})
    path = tmp_path / "jobs.jsonl"
    path.write_text("\n\n" + a + "\n   \n\t\n" + b + "\n\n")
    jobs = bb().load_jobs(path, tmp_path)
    assert [j["id"] for j in jobs] == ["one", "two"]


@pytest.mark.parametrize("content", ["", "\n", "\n\n   \n\t\n"])
def test_an_empty_jobs_file_is_invalid_jobs(tmp_path, content):
    path = tmp_path / "jobs.jsonl"
    path.write_text(content)
    with pytest.raises(Exception) as info:
        bb().load_jobs(path, tmp_path)
    assert getattr(info.value, "code", None) == "invalid_jobs"


def test_an_empty_jobs_file_exits_2_before_any_job(tmp_path, monkeypatch):
    cap = Capture(monkeypatch)
    (tmp_path / "jobs.jsonl").write_text("")
    code, _o, err = batch_main(["batch", "jobs.jsonl"], tmp_path)
    assert code == 2 and cap.calls == [] and err.startswith("bloomcall: ")


def test_unknown_keys_in_a_job_line_are_ignored(tmp_path):
    path = write_jobs(tmp_path / "jobs.jsonl", [json.dumps(
        {"task": "a", "test": "t", "id": "x", "priority": 5, "notes": {"deep": [1]}, "apply": True})])
    (job,) = bb().load_jobs(path, tmp_path)
    assert sorted(job) == ["id", "repo", "task", "test"]
    assert (job["id"], job["task"], job["test"]) == ("x", "a", "t")


# ------------------------------------------------------------------------------ ruling 63


@pytest.mark.parametrize("max_tokens, seconds", [(1001, 171), (1999, 220), (21, 122)])
def test_the_generation_allowance_rounds_up_when_20_does_not_divide_max_tokens(
        bridge_env, monkeypatch, max_tokens, seconds):
    """Ruling 63: 120 + ceil(max_tokens / 20)."""
    env = bridge_env(["hang"], deadline_in=5000.0)
    seen = _observe_upstream_timeouts(monkeypatch, env.up.port)
    post_message(env.handle, max_tokens=max_tokens)
    assert seen, "no upstream connection was observed"
    assert all(t == seconds for t in seen), seen
