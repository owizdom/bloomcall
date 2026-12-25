"""Regression tests for the conformance review of the fix round (RULINGS 47, 49, 51, 54 to 58).

Reuses by path, without editing them: the round 1 module (its git helpers, runner stubs and
unit harness) and the cascade harness (tests/fixtures/cascade/harness.py, all sixteen Services
callables faked). The runner tests drive the real bloomcall.runner against a scripted fake claude
(tests/fixtures/round2/claude) through the real sandbox. Everything binds nothing or 127.0.0.1;
git runs only in throwaway repositories under tmp_path.

Each test's docstring names the ruling it pins.
"""
import dataclasses
import importlib
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
ROUND2 = FIXTURES / "round2"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


R1 = _load("bloomcall_round2_round1", HERE / "test_review_round1.py")
H = _load("bloomcall_round2_cascade_harness", FIXTURES / "cascade" / "harness.py")
G = R1.G
bc = R1.bc


def error(code):
    return bc("contracts").BloomError(code)


@pytest.fixture
def sentinels():
    def a(*_):
        pass

    def b(*_):
        pass

    old = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    signal.signal(signal.SIGINT, a)
    signal.signal(signal.SIGTERM, b)
    try:
        yield (a, b)
    finally:
        signal.signal(signal.SIGINT, old[0])
        signal.signal(signal.SIGTERM, old[1])


SIGNALS = [(signal.SIGINT, 130), (signal.SIGTERM, 143)]


def fire_and_survive(world, signum):
    """Deliver the signal to this process. The cascade's handler records it, and raises
    KeyboardInterrupt only outside a critical section; swallowing that here leaves exactly the
    state ruling 51 is about: a signal recorded, then a different error raised."""
    try:
        world.fire(signum)
    except KeyboardInterrupt:
        pass


def assert_cancelled(w, code):
    out = w.outcome
    assert out.exit_code == code, (out, w.events)
    assert out.error == "cancelled", out
    rec = w.record()
    assert rec["result"] == "cancelled" and rec["error"] == "cancelled" and rec["exit_code"] == code
    assert rec["state"] == "finished"
    assert w.all_workspaces_removed()
    return rec


# ================================================================ 1. ruling 55: signal during apply


@pytest.mark.parametrize("signum,code", SIGNALS)
def test_a_signal_while_apply_candidate_runs_ends_the_run_cancelled_with_the_patch_kept(
        tmp_path, sentinels, signum, code):
    """Ruling 55. The fake apply signals its own process and then fails the way a killed
    `git apply` does. On HEAD the failure is caught and the run ends apply_failed, exit 5."""
    w = H.World(tmp_path, apply=True)

    def killed_apply(repo, candidate):
        w.events.append("apply")
        w.apply_calls.append((repo, candidate))
        fire_and_survive(w, signum)
        raise error("apply_failed")

    w.services = dataclasses.replace(w.services, apply_candidate=killed_apply)
    w.execute()
    assert len(w.apply_calls) == 1
    rec = w.record()
    assert w.outcome.exit_code == code, (w.outcome, rec["result"], rec["error"])
    assert rec["result"] == "cancelled" and rec["error"] == "cancelled"
    assert rec["result"] != "apply_failed" and rec["exit_code"] == code
    assert w.patches == [H.D_PATCH], "the patch was not kept"
    assert rec["patch"] is not None and rec["patch"]["path"] == "change.patch"
    assert rec["patch"]["applied"] is False
    assert w.all_workspaces_removed()
    assert signal.getsignal(signal.SIGINT) is sentinels[0]
    assert signal.getsignal(signal.SIGTERM) is sentinels[1]


# ================================================================ 2. ruling 51 gaps


@pytest.mark.parametrize("signum,code", SIGNALS)
def test_a_signal_recorded_while_the_workspace_is_created_ends_cancelled(
        tmp_path, sentinels, signum, code):
    """Ruling 51: the workspace creation fails because of the signal (SIGTERM, 143, is the
    uncovered case; SIGINT rides along)."""
    w = H.World(tmp_path)

    def failing_create(world, arm):
        fire_and_survive(world, signum)
        raise error("workspace_failed")

    w.script["d"]["create_error"] = failing_create
    w.execute()
    assert_cancelled(w, code)
    assert w.arms_run() == [] and w.allowance_calls == []
    assert w.patches == []


class _FailStoreOnce(object):
    """store_record failure injector: on the first call matching `when`, signal then fail."""

    def __init__(self, signum, when):
        self.signum, self.when, self.fired = signum, when, False

    def __call__(self, world):
        if self.fired or not self.when(world):
            return False
        self.fired = True
        fire_and_survive(world, self.signum)
        return True


STORE_POINTS = {
    "first_checkpoint": lambda w: True,
    "inside_the_agent_run": lambda w: "run_agent:d" in w.events,
    "after_capture": lambda w: "capture:d" in w.events,
}


@pytest.mark.parametrize("where", sorted(STORE_POINTS))
@pytest.mark.parametrize("signum,code", SIGNALS)
def test_a_signal_recorded_while_store_record_fails_ends_cancelled(
        tmp_path, sentinels, signum, code, where):
    """Ruling 51: a storage failure raised while a signal was being handled does not win."""
    injector = _FailStoreOnce(signum, STORE_POINTS[where])
    w = H.World(tmp_path, store_record_error=injector)
    w.execute()
    assert injector.fired, "the injection point was never reached"
    out = w.outcome
    assert out.exit_code == code and out.error == "cancelled", (out, w.events)
    rec = w.record()
    assert rec["result"] == "cancelled" and rec["exit_code"] == code
    assert w.all_workspaces_removed()
    assert w.patches == []


@pytest.mark.parametrize("signum,code", SIGNALS)
def test_a_signal_recorded_while_a_capture_git_call_fails_ends_cancelled(
        tmp_path, sentinels, signum, code):
    """Ruling 51: capture_candidate fails (a git call died) after the signal was recorded."""
    w = H.World(tmp_path)

    def failing_capture(world, workspace):
        fire_and_survive(world, signum)
        raise error("workspace_failed")

    w.script["d"]["candidate"] = failing_capture
    w.execute()
    assert w.capture_calls, "capture was never reached"
    assert_cancelled(w, code)
    assert w.arms_run() == ["d"], "a recorded signal must not hand off"
    assert w.test_calls == [] and w.patches == []


# ================================================================ 3. ruling 56 (no creation record)


@pytest.fixture
def repo_path(tmp_path):
    return G.make_repo(tmp_path / "repo")


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    (d / "run.json").write_text("{}")
    return d


@pytest.fixture
def git_shim(tmp_path, monkeypatch):
    """A git on PATH that logs cwd, GIT_CONFIG_NOSYSTEM, GIT_CONFIG_GLOBAL and arguments of every
    call, then runs the real git. Returns calls_in(tree) -> list of (nosystem, global_, args)."""
    real = shutil.which("git")
    shim_dir = tmp_path / "gitshim"
    shim_dir.mkdir()
    log = tmp_path / "git-calls.log"
    shim = shim_dir / "git"
    shim.write_text(
        '#!/bin/sh\n'
        'printf "%%s\\t%%s\\t%%s\\t%%s\\n" "$(pwd -P)" "${GIT_CONFIG_NOSYSTEM-<unset>}" '
        '"${GIT_CONFIG_GLOBAL-<unset>}" "$*" >> "%s"\n'
        'exec "%s" "$@"\n' % (log, real))
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))

    def calls_in(tree):
        tree = os.path.realpath(str(tree))
        rows = [r.split("\t", 3) for r in (log.read_text().splitlines() if log.exists() else [])]
        return [(r[1], r[2], r[3]) for r in rows
                if os.path.realpath(r[0]) == tree or r[0].startswith(tree + os.sep)]

    return calls_in


def unrecorded_worktree(tmp_path, repo_path, name="orphan"):
    """A real worktree of the user's repository that create_workspace never saw."""
    w = bc("workspace")
    r = w.inspect_repository(Path(repo_path))
    tree = tmp_path / name / "tree"
    tree.parent.mkdir()
    G.git(repo_path, "worktree", "add", "-q", "--detach", str(tree), r.base)
    ws = bc("contracts").Workspace(root=tree, home=tree.parent / "home", config=tree.parent / "config",
                                   tmp=tree.parent / "tmp")
    return r, ws


def listed_trees(repo_path):
    listing = G.out(repo_path, "worktree", "list", "--porcelain")
    return [os.path.realpath(l.split(" ", 1)[1]) for l in listing.splitlines() if l.startswith("worktree ")]


def test_capture_on_a_tree_with_no_creation_record_is_refused_and_runs_no_git_in_it(
        tmp_path, repo_path, git_shim):
    """Ruling 56. On HEAD a missing record skips the .git check and capture runs git in the tree."""
    r, ws = unrecorded_worktree(tmp_path, repo_path)
    (Path(ws.root) / "new_file.py").write_text("x = 1\n")
    assert git_shim(ws.root) == []
    with pytest.raises(bc("contracts").BloomError) as info:
        bc("workspace").capture_candidate(r, ws)
    assert info.value.code == "candidate_invalid"
    assert git_shim(ws.root) == [], "git ran in a tree with no creation record"


@pytest.mark.parametrize("locked", [False, True])
def test_remove_without_a_record_never_reads_the_trees_dot_git_and_fails_closed(
        tmp_path, repo_path, run_dir, locked):
    """Ruling 56. The orphan's .git points at the sibling attempt's admin directory. The sibling
    must survive; and the user's repository must either no longer list the orphan or
    remove_workspace must raise cleanup_failed. The locked variant keeps git itself from
    unregistering the orphan, so a compliant removal has to raise. On HEAD the orphan stays
    registered and nothing is raised."""
    w = bc("workspace")
    r = w.inspect_repository(Path(repo_path))
    sibling = w.create_workspace(r, run_dir, "c")
    r, orphan = unrecorded_worktree(tmp_path, repo_path)
    orphan_root = os.path.realpath(str(orphan.root))
    if locked:
        G.git(repo_path, "worktree", "lock", str(orphan.root))
    sibling_dot = Path(sibling.root, ".git")
    sibling_bytes = sibling_dot.read_bytes()
    Path(orphan.root, ".git").write_bytes(sibling_bytes)  # aimed at the sibling's admin directory
    admin = Path(sibling_bytes.decode().split(":", 1)[1].strip())
    assert admin.is_dir()

    raised = None
    try:
        w.remove_workspace(r, orphan)
    except bc("contracts").BloomError as exc:
        raised = exc.code

    assert admin.is_dir(), "the sibling attempt's admin directory was removed"
    assert os.path.realpath(str(sibling.root)) in listed_trees(repo_path)
    assert sibling_dot.read_bytes() == sibling_bytes
    assert raised in (None, "cleanup_failed"), raised
    if raised is None:
        assert orphan_root not in listed_trees(repo_path), \
            "remove_workspace returned quietly while the repository still lists the attempt"
    if locked:
        assert raised == "cleanup_failed"
    assert not os.path.lexists(str(orphan.root))


# ================================================================ 4. ruling 47, last sentence


@pytest.fixture
def frozen_admin():
    """Make a worktree admin directory impossible to delete (macOS user-immutable flag)."""
    frozen = []

    def freeze(path):
        os.chflags(str(path), stat.UF_IMMUTABLE)
        frozen.append(path)

    yield freeze
    for path in frozen:
        try:
            os.chflags(str(path), 0)
        except OSError:
            pass


def _admin_of(ws):
    text = Path(ws.root, ".git").read_text()
    return Path(text.split(":", 1)[1].strip())


@pytest.mark.macos_only
def test_remove_workspace_raises_when_the_recorded_admin_directory_cannot_be_removed(
        repo_path, run_dir, frozen_admin):
    """Ruling 47, last sentence: if it cannot guarantee the unregistration, it raises."""
    r, ws = R1.new_ws(repo_path, run_dir)
    admin = _admin_of(ws)
    frozen_admin(admin)
    with pytest.raises(bc("contracts").BloomError) as info:
        bc("workspace").remove_workspace(r, ws)
    assert info.value.code == "cleanup_failed"
    assert admin.is_dir(), "the admin directory was supposed to be undeletable"


@pytest.mark.macos_only
def test_the_cascade_reports_cleanup_failed_when_the_admin_directory_cannot_be_removed(
        tmp_path, frozen_admin, sentinels):
    """Ruling 47 with ruling 31: the real remove_workspace on a real worktree, driven by the
    cascade harness. A green run ends exit 3 with error cleanup_failed."""
    w = H.World(tmp_path)
    real = bc("workspace")
    w.repo = real.inspect_repository(G.make_repo(tmp_path / "real-repo"))
    run_dir = tmp_path / "real-run"
    run_dir.mkdir()

    def create(repo, _run_dir, arm):
        w.events.append("create_workspace:" + arm)
        ws = real.create_workspace(repo, run_dir, arm)
        w.ws[arm] = {"workspace": ws, "files": {}, "base": repo.base, "live": True, "run_dir": run_dir}
        frozen_admin(_admin_of(ws))
        return ws

    def remove(repo, workspace):
        arm = w.arm_of(workspace)
        w.events.append("remove:" + arm)
        w.ws[arm]["live"] = False
        real.remove_workspace(repo, workspace)

    w.services = dataclasses.replace(w.services, create_workspace=create, remove_workspace=remove)
    w.execute()
    assert "remove:d" in w.events
    assert w.outcome.exit_code == bc("contracts").ERRORS["cleanup_failed"][0] == 3
    assert w.outcome.error == "cleanup_failed"
    rec = w.record()
    assert rec["cleanup"] == "failed" and rec["error"] == "cleanup_failed"
    assert rec["result"] == "resolved" and rec["winner"] == "darkbloom"


# ================================================================ 5. ruling 49 gaps


@pytest.fixture
def agent_bin(tmp_path, monkeypatch):
    bin_dir = tmp_path / "round2-agent-bin"
    bin_dir.mkdir()
    target = bin_dir / "claude"
    shutil.copy2(str(ROUND2 / "claude"), str(target))
    target.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))

    def script(**keys):
        (bin_dir / "script.json").write_text(json.dumps(keys))

    return script


TURN_LIMIT_DOC = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True,
                             "num_turns": 60, "total_cost_usd": 0.0}) + "\n"
CREDS = bc("contracts").Credentials(darkbloom="D_TEST_CREDENTIAL_123456789", anthropic=None)


def stub_bridge(**latches):
    flags = dict(accounting_error=False, budget_denied=False, leak_detected=False)
    flags.update(latches)
    return types.SimpleNamespace(url="http://127.0.0.1:45871", client_key="k" * 43,
                                 stop=lambda: None, **flags)


def wait_for(path, seconds=20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if Path(path).exists():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("latches, expected", [
    (("accounting_error",), "accounting_error"),
    (("budget_denied",), "budget_limit"),
    (("accounting_error", "budget_denied"), "accounting_error"),
    (("leak_detected",), "turn_limit"),
])
def test_a_latch_set_with_a_turn_limit_exit_gives_the_latch_status_in_ruling_order(
        repo_path, run_dir, agent_bin, latches, expected):
    """Ruling 49 order: accounting_error, budget_limit, turn_limit, wall_limit, tool_leak. The
    agent has already printed its turn-limit result when the latch is set; the runner then stops
    it. A leak alone ranks below turn_limit."""
    _r, ws = R1.new_ws(repo_path, run_dir)
    agent_bin(result_json=TURN_LIMIT_DOC, linger=8.0)
    bridge = stub_bridge()

    def flip():
        assert wait_for(Path(ws.tmp) / "ready"), "the fake agent never started"
        for name in latches:
            setattr(bridge, name, True)

    timer = threading.Thread(target=flip)
    timer.start()
    clock = time.monotonic
    start = clock()
    result = bc("runner").run_agent("d", R1.make_request(), ws, CREDS, bridge, R1.StubSpend(),
                                    clock() + 60, clock)
    timer.join()
    assert clock() - start < 6.0, "the runner waited for the agent instead of stopping it"
    assert result.status == expected
    if expected == "turn_limit":
        assert result.turns == 60


def test_an_agent_past_the_wall_deadline_that_also_hit_the_turn_limit_is_turn_limit(
        repo_path, run_dir, agent_bin):
    """Ruling 49 order (turn_limit before wall_limit). The agent printed its turn-limit result and
    then lingered past the 2 second deadline, so the runner had to stop it."""
    _r, ws = R1.new_ws(repo_path, run_dir)
    agent_bin(result_json=TURN_LIMIT_DOC, linger=30.0)
    clock = time.monotonic
    start = clock()
    result = bc("runner").run_agent("d", R1.make_request(), ws, CREDS, stub_bridge(), R1.StubSpend(),
                                    clock() + 2.0, clock)
    waited = clock() - start
    assert waited >= 1.9, "the deadline did not bind: the agent ended by itself after %.2fs" % waited
    assert result.status == "turn_limit"
    assert result.turns == 60


# ================================================================ 6. ruling 57


def test_every_capture_git_command_runs_with_no_system_and_a_null_global_config(
        repo_path, run_dir, git_shim):
    """Ruling 57. On HEAD GIT_CONFIG_NOSYSTEM is 0 and GIT_CONFIG_GLOBAL is not set."""
    r, ws = R1.new_ws(repo_path, run_dir)
    (Path(ws.root) / "new_file.py").write_text("x = 1\n")
    before = len(git_shim(ws.root))
    cand = bc("workspace").capture_candidate(r, ws)
    assert "new_file.py" in cand.paths
    rows = git_shim(ws.root)[before:]
    assert len(rows) >= 4, rows  # rev-parse x2, read-tree, add, diff x2
    for nosystem, global_, args in rows:
        assert nosystem == "1", (nosystem, args)
        assert global_ == os.devnull, (global_, args)


def test_a_clean_filter_from_the_global_config_does_not_run_during_capture(
        tmp_path, repo_path, run_dir, monkeypatch):
    """Ruling 57, behaviour. HOME/.gitconfig defines a clean filter and the tree's .gitattributes
    selects it. A control first proves that plain git with that HOME does run the filter."""
    home = tmp_path / "user-home"
    home.mkdir()
    marker = tmp_path / "FILTER-RAN"
    (home / ".gitconfig").write_text('[filter "x"]\n\tclean = "touch %s; cat"\n' % marker)
    monkeypatch.setenv("HOME", str(home))
    r, ws = R1.new_ws(repo_path, run_dir)
    (Path(ws.root) / "new_file.py").write_text("x = 1\n")
    (Path(ws.root) / ".gitattributes").write_text("* filter=x\n")

    env = {"PATH": os.environ["PATH"], "HOME": str(home), "GIT_INDEX_FILE": str(tmp_path / "control-index")}
    proc = subprocess.run(["git", "add", "-A"], cwd=str(ws.root), env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    assert proc.returncode == 0, proc.stderr
    assert marker.exists(), "control failed: the global filter does not run under plain git"
    marker.unlink()

    cand = bc("workspace").capture_candidate(r, ws)
    assert "new_file.py" in cand.paths
    assert not marker.exists(), "a filter from the global configuration ran during capture"


# ================================================================ 7. ruling 58

LATCH_LOW, LATCH_HIGH = 0.5, 0.7
TOLERANCE_LOW = 0.02   # clock quantisation between the timer thread and the agent process
TOLERANCE_HIGH = 0.15  # SIGTERM delivery and the agent's Python handler running on a loaded machine


def test_the_runner_starts_stopping_the_agent_half_a_second_after_the_latch(
        repo_path, run_dir, agent_bin):
    """Ruling 58. The latch is flipped by a thread once the agent is up and has installed its
    SIGTERM handler; the agent stamps time.monotonic() (one system-wide clock on this machine)
    when SIGTERM arrives. The gap must lie in [0.5, 0.7] seconds, widened by TOLERANCE_LOW below
    and TOLERANCE_HIGH above."""
    _r, ws = R1.new_ws(repo_path, run_dir)
    agent_bin(stamp_term=True, linger=30.0)
    bridge = stub_bridge()
    flipped = []

    def flip():
        assert wait_for(Path(ws.tmp) / "ready"), "the fake agent never started"
        time.sleep(0.3)
        flipped.append(time.monotonic())
        bridge.leak_detected = True

    timer = threading.Thread(target=flip)
    timer.start()
    clock = time.monotonic
    result = bc("runner").run_agent("d", R1.make_request(), ws, CREDS, bridge, R1.StubSpend(),
                                    clock() + 60, clock)
    timer.join()
    stamp = Path(ws.tmp) / "term-at"
    assert stamp.exists(), "the agent never saw SIGTERM (status %s)" % result.status
    gap = float(stamp.read_text()) - flipped[0]
    assert LATCH_LOW - TOLERANCE_LOW <= gap <= LATCH_HIGH + TOLERANCE_HIGH, gap
    assert result.status == "tool_leak"
