"""Track 2, execution: runner (agent and test command), sandbox and cancellation.

Spec 0009 section 4, draft 1 sections 4.5 to 4.7 and 4.9, acceptance rows AT15, AT16, AT23, AT24, AT31.
The agent is the scripted fake in tests/fixtures/agent/claude, found through PATH. It never touches a
network and never is the real Claude Code. It records what it was given to $TMPDIR/agent-record.json,
which is the attempt's private temporary directory (Workspace.tmp), and takes its behaviour from a
script.json beside the executable.
"""
import importlib
import importlib.util
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
_spec = importlib.util.spec_from_file_location("bloomcall_test_gitrepo", str(HERE / "fixtures" / "git" / "gitrepo.py"))
G = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(G)
FAKE_AGENT = HERE / "fixtures" / "agent" / "claude"

D_KEY = "D_TEST_CREDENTIAL_123456789"
C_KEY = "C_TEST_CREDENTIAL_123456789"
BRIDGE_URL = "http://127.0.0.1:45871"
BRIDGE_TOKEN = "local-bridge-credential-abcdef0123456789"
FAILURE_STATUSES = {"agent_error", "turn_limit", "wall_limit", "tool_leak", "cancelled", "infra_error"}


def bc(name):
    return importlib.import_module("bloomcall." + name)


# ---------------------------------------------------------------- scaffolding


class StubSpend(object):
    """Duck-typed SpendGuard with plenty of room; track 3 tests the real one."""

    def __init__(self, available=3000000):
        self._available = available
        self.reservations = []

    def available(self):
        return self._available

    def reserve(self, arm, maximum_microusd):
        self.reservations.append((arm, maximum_microusd))
        return len(self.reservations)

    def settle(self, reservation, actual_microusd):
        pass

    def totals(self, arm=None):
        return (0, 0)


def make_request(turns=60, seconds=1800, test="python3 -m unittest", task="Fix empty input."):
    c = bc("contracts")
    return c.Request(task=task, test=test, apply=False, limits=c.Limits(turns=turns, seconds=seconds, budget_microusd=3000000), mode="cascade")


def credentials():
    return bc("contracts").Credentials(darkbloom=D_KEY, anthropic=C_KEY)


def bridge_handle():
    return types.SimpleNamespace(url=BRIDGE_URL, client_key=BRIDGE_TOKEN, stop=lambda: None)


RELAY_URL = "http://127.0.0.1:45901"
RELAY_TOKEN = "relay-client-token-for-arm-c"


def relay_handle():
    """The Claude relay's handle (spec 0012): the c arm talks to it, never to Anthropic."""
    return types.SimpleNamespace(url=RELAY_URL, client_key=RELAY_TOKEN, stop=lambda: None)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_dead(pid, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def wait_for(path, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if Path(path).exists() and Path(path).read_text().strip():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(autouse=True)
def hostile_parent_environment(monkeypatch):
    """The test process holds both keys and every override a child must not inherit."""
    monkeypatch.setenv("DARKBLOOM_API_KEY", D_KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", C_KEY)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://evil.invalid:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:proxysecret@evil.invalid:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://user:proxysecret@evil.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://user:proxysecret@evil.invalid:3128")
    monkeypatch.setenv("GIT_ASKPASS", "/nonexistent/askpass")
    monkeypatch.setenv("HEARTH_API_KEY_FILE", "/nonexistent/keyfile")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/nonexistent/claude-config")


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """Install the fake as `claude` first on PATH. Call agent(script_dict) before each run."""
    bin_dir = tmp_path / "agent-bin"
    bin_dir.mkdir()
    target = bin_dir / "claude"
    shutil.copy2(str(FAKE_AGENT), str(target))
    target.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))

    def install(script):
        (bin_dir / "script.json").write_text(json.dumps(script))
        return bin_dir

    install.bin_dir = bin_dir
    install({})
    return install


@pytest.fixture
def repo(tmp_path):
    return G.make_repo(tmp_path / "repo")


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    (d / "run.json").write_text("{}")
    return d


def new_ws(repo_path, run_dir, arm="d"):
    w = bc("workspace")
    r = w.inspect_repository(Path(repo_path))
    return r, w.create_workspace(r, run_dir, arm)


def record_of(ws):
    return json.loads((ws.tmp / "agent-record.json").read_text())


def run_agent(arm, ws, request=None, bridge="auto", seconds=120.0, clock=time.monotonic, spend=None):
    request = request or make_request()
    if bridge == "auto":
        bridge = bridge_handle() if arm == "d" else relay_handle()
    deadline = clock() + seconds
    return bc("runner").run_agent(arm, request, ws, credentials(), bridge, spend or StubSpend(), deadline, clock)


def run_test(command, ws, seconds=60.0, clock=time.monotonic):
    return bc("runner").run_test(command, ws, clock() + seconds, clock)


# ---------------------------------------------------------------- prompt


def test_build_prompt_matches_section_4_6_exactly():
    prompt = bc("runner").build_prompt("Fix empty input.", "python3 -m unittest")
    assert prompt == (
        "Fix empty input.\n"
        "\n"
        "The repository is in the current directory.\n"
        "Resolve the task by editing the repository.\n"
        "The test command is:\n"
        "python3 -m unittest\n"
        "Do not commit, push, or change Git configuration.\n"
        "Do not weaken or delete tests to make them pass.\n"
    )


def test_build_prompt_substitutes_task_and_command_verbatim():
    task = "Handle \"quotes\", {braces}, $VARS and\nnewlines."
    command = "pytest -k 'a and b' && echo \"$HOME\""
    prompt = bc("runner").build_prompt(task, command)
    assert prompt.startswith(task + "\n\nThe repository is in the current directory.\n")
    assert "The test command is:\n" + command + "\nDo not commit" in prompt
    assert prompt.endswith("make them pass.\n") and not prompt.endswith("\n\n")


# ---------------------------------------------------------------- invocation of the agent


def test_darkbloom_agent_invocation_is_exactly_the_section_4_6_vector(repo, run_dir, agent):
    _r, ws = new_ws(repo, run_dir, "d")
    request = make_request(turns=37)
    run_agent("d", ws, request)
    rec = record_of(ws)
    assert os.path.basename(rec["argv"][0]) == "claude"
    assert rec["argv"][1:] == [
        "-p", bc("runner").build_prompt(request.task, request.test),
        "--bare", "--output-format", "json",
        "--max-turns", "37",
        "--allowedTools", "Bash", "Edit", "Write", "Read", "Glob", "Grep", "MultiEdit", "TodoWrite",
        "--model", "claude-opus-5-5",
        "--disallowedTools", "WebSearch", "WebFetch",
    ]


def test_claude_agent_invocation_appends_the_budget_flag(repo, run_dir, agent):
    _r, ws = new_ws(repo, run_dir, "c")
    request = make_request(turns=12)
    run_agent("c", ws, request)
    argv = json.loads((ws.tmp / "agent-record.json").read_text())["argv"]
    base = [
        "-p", bc("runner").build_prompt(request.task, request.test),
        "--bare", "--output-format", "json", "--max-turns", "12",
        "--allowedTools", "Bash", "Edit", "Write", "Read", "Glob", "Grep", "MultiEdit", "TodoWrite",
        "--model", "claude-opus-5-5",
        "--disallowedTools", "WebSearch", "WebFetch", "--max-budget-usd",
    ]
    assert argv[1:-1] == base
    allowance = argv[-1]
    assert re.fullmatch(r"\d+\.\d{6}", allowance), allowance  # six fractional digits, no exponent
    assert 0 < float(allowance) <= 3.0


def test_darkbloom_agent_never_gets_a_budget_flag(repo, run_dir, agent):
    _r, ws = new_ws(repo, run_dir, "d")
    run_agent("d", ws)
    assert "--max-budget-usd" not in record_of(ws)["argv"]


@pytest.mark.parametrize("arm", ["d", "c"])
def test_agent_runs_in_its_worktree_root_with_null_stdin_in_its_own_process_group(repo, run_dir, agent, arm):
    _r, ws = new_ws(repo, run_dir, arm)
    run_agent(arm, ws)
    rec = record_of(ws)
    assert rec["cwd"] == str(ws.root.resolve())
    assert rec["stdin_devnull"] is True
    assert rec["pgid"] == rec["pid"]  # leader of a new process group, so the whole group can be stopped


def test_darkbloom_agent_environment(repo, run_dir, agent):
    _r, ws = new_ws(repo, run_dir, "d")
    run_agent("d", ws)
    env = record_of(ws)["env"]
    assert env["ANTHROPIC_BASE_URL"] == BRIDGE_URL
    assert BRIDGE_TOKEN in env.values()  # the fresh local bridge credential
    _assert_private_dirs_and_no_leaks(env, ws)
    assert not any(C_KEY in v for v in env.values())


def test_claude_agent_environment_has_no_bridge_and_no_darkbloom_key(repo, run_dir, agent):
    _r, ws = new_ws(repo, run_dir, "c")
    run_agent("c", ws)
    env = record_of(ws)["env"]
    assert env["ANTHROPIC_BASE_URL"] == RELAY_URL and env["ANTHROPIC_API_KEY"] == RELAY_TOKEN
    assert not any(C_KEY in v for v in env.values())  # the real key stays in the relay
    assert env.get("ANTHROPIC_BASE_URL") != BRIDGE_URL
    assert "evil.invalid" not in env.get("ANTHROPIC_BASE_URL", "")
    assert not any(BRIDGE_URL in v or BRIDGE_TOKEN in v for v in env.values())
    _assert_private_dirs_and_no_leaks(env, ws)


def _assert_private_dirs_and_no_leaks(env, ws):
    assert Path(env["HOME"]).resolve() == ws.home.resolve()
    assert Path(env["CLAUDE_CONFIG_DIR"]).resolve() == ws.config.resolve()
    assert Path(env["TMPDIR"]).resolve() == ws.tmp.resolve()
    # Ruling 60, from the first live run: Claude Code keeps its scratch files under CLAUDE_CODE_TMPDIR,
    # and without it tries /tmp/claude-<uid>, which the sandbox denies.
    assert Path(env["CLAUDE_CODE_TMPDIR"]).resolve() == ws.tmp.resolve()
    assert env["TMPPREFIX"].startswith(str(ws.tmp))
    assert not any(D_KEY in v for v in env.values())
    for name in ("DARKBLOOM_API_KEY", "HEARTH_API_KEY_FILE", "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "GIT_ASKPASS"):
        assert name not in env, name
    assert not any("proxysecret" in v for v in env.values())
    assert "PATH" in env


# ---------------------------------------------------------------- reading the agent's result


def test_success_result(repo, run_dir, agent):
    agent({"turns": 2, "edits": {"src/parser.py": "x = 1\n"}})
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_agent("d", ws)
    assert res.status not in FAILURE_STATUSES
    assert res.exit_code == 0
    assert res.turns == 2
    assert isinstance(res.elapsed_ms, int) and res.elapsed_ms >= 0
    assert (ws.root / "src" / "parser.py").read_text() == "x = 1\n"


def test_claude_session_reports_its_cost_in_microdollars(repo, run_dir, agent):
    agent({"cost": 0.002})
    _r, ws = new_ws(repo, run_dir, "c")
    res = run_agent("c", ws)
    assert res.status not in FAILURE_STATUSES
    assert res.reported_microusd == 2000


@pytest.mark.parametrize(
    "script, exit_code",
    [
        ({"is_error": True, "subtype": "error_during_execution"}, 0),   # structured error, process exit 0 (AT9)
        ({"is_error": True, "subtype": "success"}, 0),
        ({"exit": 1}, 1),                                              # valid success JSON but nonzero exit (AT10)
        ({"exit": 2, "stdout": ""}, 2),
        ({"stdout": "this is not json at all\n"}, 0),                  # malformed
        ({"stdout": "{\"type\": \"result\", \"subtype\": \"succ"}, 0),  # truncated
        ({"stdout": ""}, 0),                                           # no JSON
        ({"stdout": "[]\n"}, 0),
        ({"stdout": "{\"type\": \"assistant\"}\n"}, 0),
    ],
    ids=["error-exit0", "is_error-success-subtype", "exit1", "exit2-empty", "malformed", "truncated", "empty", "json-array", "wrong-type"],
)
@pytest.mark.parametrize("arm", ["d", "c"])
def test_error_shapes_become_agent_error(repo, run_dir, agent, arm, script, exit_code):
    agent(dict(script, edits={"src/parser.py": "x = 1\n"}))
    _r, ws = new_ws(repo, run_dir, arm)
    res = run_agent(arm, ws)
    assert res.status == "agent_error"
    assert res.exit_code == exit_code


def test_zero_exit_alone_is_not_success(repo, run_dir, agent):
    agent({"stdout": "Task complete. All tests pass.\n"})
    _r, ws = new_ws(repo, run_dir, "d")
    assert run_agent("d", ws).status == "agent_error"


@pytest.mark.parametrize("arm", ["d", "c"])
def test_turn_limit_is_reported_and_no_turn_runs_beyond_it(repo, run_dir, agent, arm):
    """AT23."""
    agent({"wanted_turns": 10})
    _r, ws = new_ws(repo, run_dir, arm)
    res = run_agent(arm, ws, make_request(turns=3))
    assert res.status == "turn_limit"
    assert res.turns == 3
    argv = record_of(ws)["argv"]
    assert argv[argv.index("--max-turns") + 1] == "3"


# ---------------------------------------------------------------- deadline and process group (AT24)


def test_wall_deadline_stops_the_whole_process_group(repo, run_dir, agent):
    agent({"sleep": 60, "child": True, "edits": {"src/parser.py": "x = 1\n"}})
    _r, ws = new_ws(repo, run_dir, "d")
    started = time.monotonic()
    res = run_agent("d", ws, seconds=1.5)
    took = time.monotonic() - started
    assert res.status == "wall_limit"
    assert took < 1.5 + 2.0 + 4.0
    assert took >= 1.0
    assert res.exit_code in (-signal.SIGTERM, None)
    rec = record_of(ws)
    child = int(wait_for(ws.tmp / "child.pid") and (ws.tmp / "child.pid").read_text())
    assert wait_dead(rec["pid"]) and wait_dead(child)
    assert isinstance(res.elapsed_ms, int) and 1000 <= res.elapsed_ms < 8000


def test_group_that_ignores_sigterm_is_killed_after_two_seconds(repo, run_dir, agent):
    agent({"sleep": 60, "child": True, "ignore_term": True})
    _r, ws = new_ws(repo, run_dir, "c")
    started = time.monotonic()
    res = run_agent("c", ws, seconds=1.0)
    took = time.monotonic() - started
    assert res.status == "wall_limit"
    assert 1.0 + 1.5 <= took < 1.0 + 2.0 + 4.0  # TERM at the deadline, KILL after the two second grace
    assert res.exit_code in (-signal.SIGKILL, None)
    rec = record_of(ws)
    child = int((ws.tmp / "child.pid").read_text())
    assert wait_dead(rec["pid"]) and wait_dead(child)


def test_a_finished_agent_leaves_no_child_behind(repo, run_dir, agent):
    agent({"child": True})
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_agent("d", ws)
    assert res.status not in FAILURE_STATUSES
    child = int((ws.tmp / "child.pid").read_text())
    assert wait_dead(child)


def test_agent_deadline_is_measured_on_the_clock_it_was_given(repo, run_dir, agent):
    """A clock far in the past must not make an unexpired deadline look expired."""
    agent({})
    _r, ws = new_ws(repo, run_dir, "d")
    skewed = lambda: time.monotonic() - 1000000.0
    res = run_agent("d", ws, seconds=60, clock=skewed)
    assert res.status not in FAILURE_STATUSES
    assert res.exit_code == 0


# ---------------------------------------------------------------- the user's checkout after every outcome


@pytest.mark.parametrize(
    "script, seconds",
    [
        ({"edits": {"src/parser.py": "x = 1\n"}}, 60),
        ({"edits": {"d-only.txt": "x\n"}, "exit": 1}, 60),
        ({"edits": {"src/parser.py": "x = 1\n"}, "wanted_turns": 99}, 60),
        ({"edits": {"src/parser.py": "x = 1\n"}, "sleep": 60, "child": True}, 1.0),
        ({"stdout": "garbage"}, 60),
    ],
    ids=["success", "exit1", "turn_limit", "wall_limit", "malformed"],
)
def test_users_checkout_unchanged_and_nothing_registered_after_every_outcome(repo, run_dir, agent, script, seconds):
    before = G.checkout_state(repo)
    agent(script)
    r, ws = new_ws(repo, run_dir, "d")
    run_agent("d", ws, make_request(turns=5), seconds=seconds)
    w = bc("workspace")
    w.capture_candidate(r, ws)
    w.remove_workspace(r, ws)
    assert G.checkout_state(repo) == before
    assert G.worktree_paths(repo) == [repo.resolve()]
    assert not ws.root.exists()


def test_candidate_after_an_agent_run_counts_the_source_change(repo, run_dir, agent):
    agent({"edits": {"src/parser.py": "x = 1\n", "README.md": "changed\n"}})
    r, ws = new_ws(repo, run_dir, "d")
    run_agent("d", ws)
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.paths == ("README.md", "src/parser.py")
    assert cand.source_paths == ("src/parser.py",)


# ---------------------------------------------------------------- AT15 and AT16: the second attempt


def test_claude_prompt_matches_and_carries_nothing_from_the_failed_darkbloom_attempt(repo, run_dir, agent):
    marker = "DISTINCTIVE-MARKER-7731"
    request = make_request()
    r = bc("workspace").inspect_repository(repo)
    w = bc("workspace")
    before = G.checkout_state(repo)

    agent({"edits": {"d-only.txt": marker + "\n", "src/parser.py": "# " + marker + "\n"}, "exit": 1,
           "stdout": json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                                 "num_turns": 1, "result": marker})})
    d = w.create_workspace(r, run_dir, "d")
    run_agent("d", d, request)
    d_prompt = record_of(d)["prompt"]
    cand = w.capture_candidate(r, d)
    assert b"d-only.txt" in cand.patch

    agent({"edits": {"src/parser.py": "x = 2\n"}})
    c = w.create_workspace(r, run_dir, "c")
    run_agent("c", c, request)
    c_rec = record_of(c)
    expected = bc("runner").build_prompt(request.task, request.test)
    assert d_prompt == expected
    assert c_rec["prompt"] == expected
    assert marker not in json.dumps(c_rec["argv"])
    assert c_rec["cwd"] != record_of(d)["cwd"]
    assert not (c.root / "d-only.txt").exists()
    assert G.out(c.root, "rev-parse", "HEAD") == r.base
    assert G.checkout_state(repo) == before


# ---------------------------------------------------------------- the test command is the judge


def test_passing_command(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_test("exit 0", ws)
    assert (res.status, res.exit_code) == ("passed", 0)
    assert isinstance(res.elapsed_ms, int) and res.elapsed_ms >= 0


def test_failing_command_keeps_its_exit_code(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_test("exit 3", ws)
    assert (res.status, res.exit_code) == ("failed", 3)


@pytest.mark.parametrize("command", ["exit 127", "definitely-not-a-real-command-xyz --flag"], ids=["literal-127", "command-not-found"])
def test_exit_127_is_a_failed_test_not_a_pass(repo, run_dir, command):
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_test(command, ws)
    assert (res.status, res.exit_code) == ("failed", 127)


def test_command_killed_by_a_signal_is_failed(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_test("kill -9 $$", ws)
    assert res.status == "failed"


def test_command_runs_from_the_workspace_root_as_one_shell_argument(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    command = 'pwd -P > cwd.txt; test -f Makefile && test -f src/parser.py; echo "a b" "$((1+1))" > out.txt; exit 5'
    res = run_test(command, ws)
    assert (res.status, res.exit_code) == ("failed", 5)
    assert (ws.root / "cwd.txt").read_text().strip() == str(ws.root.resolve())
    assert (ws.root / "out.txt").read_text().strip() == "a b 2"


def test_test_command_gets_neither_key_nor_inherited_overrides(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    res = run_test("env > env.txt", ws)
    assert res.status == "passed"
    text = (ws.root / "env.txt").read_text()
    assert D_KEY not in text and C_KEY not in text and "proxysecret" not in text and "evil.invalid" not in text
    assert "DARKBLOOM_API_KEY" not in text and "ANTHROPIC_API_KEY" not in text
    lines = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    assert Path(lines["TMPDIR"]).resolve() == ws.tmp.resolve()
    assert Path(lines["HOME"]).resolve() == ws.home.resolve()


def test_test_deadline_is_red_timeout_and_stops_the_group(repo, run_dir):
    """AT24 during judging."""
    _r, ws = new_ws(repo, run_dir, "d")
    started = time.monotonic()
    res = run_test("sleep 300 & echo $! > child.pid; wait", ws, seconds=1.2)
    took = time.monotonic() - started
    assert (res.status, res.exit_code) == ("timeout", None)
    assert 1.0 <= took < 1.2 + 2.0 + 4.0
    assert wait_dead(int((ws.root / "child.pid").read_text()))
    assert isinstance(res.elapsed_ms, int) and res.elapsed_ms >= 1000


def test_test_group_ignoring_sigterm_is_killed(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    started = time.monotonic()
    res = run_test("trap '' TERM; sleep 300 & echo $! > child.pid; while :; do sleep 1; done", ws, seconds=1.0)
    took = time.monotonic() - started
    assert res.status == "timeout"
    assert took < 1.0 + 2.0 + 4.0
    assert wait_dead(int((ws.root / "child.pid").read_text()))


def test_test_deadline_uses_the_given_clock(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    skewed = lambda: time.monotonic() - 1000000.0
    res = run_test("exit 0", ws, seconds=60, clock=skewed)
    assert res.status == "passed"


def test_files_written_by_the_test_run_do_not_touch_the_users_checkout(repo, run_dir):
    before = G.checkout_state(repo)
    r, ws = new_ws(repo, run_dir, "d")
    run_test("echo out > generated.txt; mkdir -p .cache && echo x > .cache/y", ws)
    bc("workspace").remove_workspace(r, ws)
    assert G.checkout_state(repo) == before


# ---------------------------------------------------------------- sandbox


def sandboxed(arm, ws, command):
    argv = bc("sandbox").sandbox_argv(arm, ws, ["/bin/sh", "-c", command])
    return subprocess.run(argv, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)


def test_sandbox_argv_is_a_list_of_strings_ending_in_the_wrapped_command(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    for arm in ("d", "c", "test"):
        argv = bc("sandbox").sandbox_argv(arm, ws, ["/bin/sh", "-c", "true"])
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert argv[-3:] == ["/bin/sh", "-c", "true"]
        assert len(argv) > 3


def test_sandbox_allows_work_in_its_own_directories(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    for arm in ("d", "c", "test"):
        cmd = (
            "echo a > %(r)s/w.txt && echo b > %(t)s/t.txt && echo c > %(c)s/c.txt && echo d > %(h)s/h.txt"
            " && cat %(r)s/README.md >/dev/null"
        ) % {"r": ws.root, "t": ws.tmp, "c": ws.config, "h": ws.home}
        proc = sandboxed(arm, ws, cmd)
        assert proc.returncode == 0, (arm, proc.stderr)
        assert (ws.root / "w.txt").exists() and (ws.tmp / "t.txt").exists()


@pytest.mark.parametrize("arm", ["d", "c", "test"])
def test_sandbox_denies_the_original_checkout_other_attempts_and_the_run_record(repo, run_dir, arm):
    r = bc("workspace").inspect_repository(repo)
    w = bc("workspace")
    d = w.create_workspace(r, run_dir, "d")
    c = w.create_workspace(r, run_dir, "c")
    own, other = (d, c) if arm != "c" else (c, d)
    (run_dir / "change.patch").write_text("patch\n")
    before = G.checkout_state(repo)
    targets_write = [repo / "README.md", repo / "new-file.txt", other.root / "pwn.txt", other.tmp / "pwn.txt",
                     run_dir / "run.json", run_dir / "change.patch", run_dir / "pwn.txt"]
    for t in targets_write:
        proc = sandboxed(arm, own, "echo pwn >> '%s'" % t)
        assert proc.returncode != 0, "write allowed to %s" % t
    assert (run_dir / "run.json").read_text() == "{}" and (run_dir / "change.patch").read_text() == "patch\n"
    assert not (other.root / "pwn.txt").exists() and not (repo / "new-file.txt").exists()
    for t in (repo / "src" / "parser.py", other.root / "README.md", run_dir / "run.json", run_dir / "change.patch"):
        proc = sandboxed(arm, own, "cat '%s'" % t)
        assert proc.returncode != 0, "read allowed from %s" % t
    assert G.checkout_state(repo) == before


@pytest.mark.parametrize("arm", ["d", "c", "test"])
def test_sandbox_denies_the_shared_git_administration_directory(repo, run_dir, arm):
    _r, ws = new_ws(repo, run_dir, arm if arm != "test" else "d")
    admin = str((repo / ".git").resolve())
    gitdir = (ws.root / ".git").read_text().split("gitdir:", 1)[1].strip()
    before = G.gitdir_state(repo)
    for t in (admin + "/config", admin + "/HEAD", gitdir + "/HEAD", admin + "/pwn"):
        assert sandboxed(arm, ws, "echo pwn >> '%s'" % t).returncode != 0, t
    assert sandboxed(arm, ws, "cat '%s/config'" % admin).returncode != 0
    assert G.gitdir_state(repo) == before


def test_sandbox_denies_writes_through_a_symlink_that_leaves_the_workspace(repo, run_dir, tmp_path):
    _r, ws = new_ws(repo, run_dir, "d")
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(ws.root / "escape"))
    os.symlink(str(repo / "README.md"), str(ws.root / "readme-link"))
    for arm in ("d", "c", "test"):
        assert sandboxed(arm, ws, "echo pwn > escape/f.txt").returncode != 0
        assert sandboxed(arm, ws, "echo pwn >> readme-link").returncode != 0
    assert not (outside / "f.txt").exists()
    assert (repo / "README.md").read_text() == G.FILES["README.md"]
    control = subprocess.run(["/bin/sh", "-c", "echo ok > '%s/f.txt'" % outside])
    assert control.returncode == 0  # the unsandboxed control writes there, so the denial above is real


@pytest.mark.macos_only
def test_sandboxed_tests_cannot_reach_loopback_services(repo, run_dir):
    _r, ws = new_ws(repo, run_dir, "d")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    try:
        control = subprocess.run(["/usr/bin/nc", "-z", "-w", "2", "127.0.0.1", str(port)])
        assert control.returncode == 0
        assert sandboxed("test", ws, "/usr/bin/nc -z -w 2 127.0.0.1 %d" % port).returncode != 0
    finally:
        srv.close()


def test_agent_probes_run_under_the_sandbox(repo, run_dir, agent):
    """The agent launched by run_agent is confined: it cannot write or read outside its workspace."""
    r = bc("workspace").inspect_repository(repo)
    w = bc("workspace")
    d = w.create_workspace(r, run_dir, "d")
    c = w.create_workspace(r, run_dir, "c")
    gitdir = (d.root / ".git").read_text().split("gitdir:", 1)[1].strip()
    writes = [str(repo / "README.md"), str(repo / ".git" / "config"), gitdir + "/HEAD", str(c.root / "pwn.txt"), str(run_dir / "run.json")]
    reads = [str(repo / "src" / "parser.py"), str(c.root / "README.md")]
    agent({"probe_writes": writes, "probe_reads": reads})
    before = G.checkout_state(repo)
    run_agent("d", d)
    probes = record_of(d)["probes"]
    assert probes == dict([("write:" + p, "denied") for p in writes] + [("read:" + p, "denied") for p in reads])
    assert G.checkout_state(repo) == before
    assert (run_dir / "run.json").read_text() == "{}"


# ---------------------------------------------------------------- SIGINT leaves nothing behind (AT31)

HARNESS = r'''
import json, os, signal, sys, time, types
from pathlib import Path

sys.path.insert(0, sys.argv[1])
signal.signal(signal.SIGINT, signal.default_int_handler)
from bloomcall import contracts as C, runner as R, workspace as W

repo_path, run_dir, phase = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
repo = W.inspect_repository(repo_path)
ws = W.create_workspace(repo, run_dir, "d")
TEST = "sleep 300 & echo $! > child.pid; wait"
request = C.Request(task="Fix empty input.", test=TEST, apply=False, limits=C.Limits(60, 600, 3000000), mode="cascade")
creds = C.Credentials(darkbloom="D_TEST_CREDENTIAL_123456789", anthropic=None)
bridge = types.SimpleNamespace(url="http://127.0.0.1:45871", client_key="local-token", stop=lambda: None)


class Spend(object):
    def available(self): return 3000000
    def reserve(self, arm, maximum): return 1
    def settle(self, reservation, actual): pass
    def totals(self, arm=None): return (0, 0)


print(json.dumps({"root": str(ws.root), "tmp": str(ws.tmp)}), flush=True)
deadline = time.monotonic() + 600
outcome = "returned"
try:
    if phase == "agent":
        res = R.run_agent("d", request, ws, creds, bridge, Spend(), deadline, time.monotonic)
    else:
        res = R.run_test(TEST, ws, deadline, time.monotonic)
    outcome = "result:" + res.status
except KeyboardInterrupt:
    outcome = "interrupted"
pidfile = (ws.tmp if phase == "agent" else ws.root) / "child.pid"
pid = int(pidfile.read_text())
try:
    os.kill(pid, 0)
    alive = True
except ProcessLookupError:
    alive = False
print(json.dumps({"outcome": outcome, "child": pid, "child_alive_at_interrupt": alive}), flush=True)
W.remove_workspace(repo, ws)
sys.exit(130)
'''


@pytest.mark.parametrize("phase", ["agent", "test"])
def test_sigint_leaves_no_child_no_worktree_and_an_unchanged_checkout(repo, run_dir, agent, tmp_path, phase):
    agent({"sleep": 300, "child": True, "edits": {"src/parser.py": "x = 1\n"}})
    before = G.checkout_state(repo)
    script = tmp_path / "harness.py"
    script.write_text(HARNESS)
    env = dict(os.environ)
    proc = subprocess.Popen(
        [sys.executable, str(script), str(REPO_ROOT), str(repo), str(run_dir), phase],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, universal_newlines=True,
    )
    try:
        line = proc.stdout.readline()
        assert line, "harness produced no workspace line; stderr=%r" % proc.communicate(timeout=30)[1]
        first = json.loads(line)
        pidfile = Path(first["tmp"] if phase == "agent" else first["root"]) / "child.pid"
        assert wait_for(pidfile), "the workload never started; stderr=%r" % (proc.poll() is not None and proc.stderr.read())
        proc.send_signal(signal.SIGINT)
        line = proc.stdout.readline()
        assert line, "harness did not report after SIGINT; stderr=%r" % proc.communicate(timeout=30)[1]
        second = json.loads(line)
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert second["outcome"] in ("interrupted", "result:cancelled")
    assert second["child_alive_at_interrupt"] is False  # the runner stopped the group before returning control
    assert proc.returncode == 130
    assert wait_dead(second["child"])
    assert not Path(first["root"]).exists()
    assert not Path(first["tmp"]).exists()
    assert G.worktree_paths(repo) == [repo.resolve()]
    admin = repo / ".git" / "worktrees"
    assert not admin.exists() or list(admin.iterdir()) == []
    assert G.checkout_state(repo) == before
