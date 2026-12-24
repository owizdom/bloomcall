"""Regression tests for the eight findings of review round 1 (RULINGS 44 to 53).

Each test is written to fail on HEAD 8a78f58 for the reason named in its docstring. They build
on the offline integration harness (tests/test_integration.py, loaded by path: its World drives
the real bloomcall.cli.main with a scripted fake claude and a scripted loopback Darkbloom) and on
small unit harnesses of their own. Nothing leaves the machine; every server binds 127.0.0.1.

The fake claude for these tests is tests/fixtures/round1/claude: the integration stand-in plus a
`shell` script key, so a test can play an agent that attacks its own worktree.
"""
import importlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
ROUND1 = FIXTURES / "round1"
REPO_ROOT = HERE.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


G = _load("bloomcall_round1_gitrepo", FIXTURES / "git" / "gitrepo.py")
I = _load("bloomcall_round1_integration", HERE / "test_integration.py")

FAKE_AGENT = FIXTURES / "agent" / "claude"
BUGGY, FIXED, STILL_WRONG = I.BUGGY, I.FIXED, I.STILL_WRONG
HANDOFF = I.HANDOFF
PYTHON = "/usr/bin/python3"


def bc(name):
    return importlib.import_module("bloomcall." + name)


# ======================================================================== end to end world


class World1(I.World):
    """The integration world with the round 1 claude and a snapshot of the checkout's .git."""

    def __init__(self, tmp_path, monkeypatch, scripts):
        super().__init__(tmp_path, monkeypatch, scripts)
        shutil.copy(str(ROUND1 / "claude"), str(self.bin / "claude"))
        self.git_before = G.gitdir_state(self.repo)

    def run_raw(self, argv, env=None):
        """Run the real command without the harness's leftover assertions."""
        out, err = io.StringIO(), io.StringIO()
        code = bc("cli").main(list(argv), cwd=self.repo, env=self.env() if env is None else env,
                              stdout=out, stderr=err, services=None)
        self.result = (code, out.getvalue(), err.getvalue())
        return self.result

    def trees(self):
        listing = G.out(self.repo, "worktree", "list", "--porcelain")
        return [l for l in listing.splitlines() if l.startswith("worktree ")]

    def admin_entries(self):
        admin = self.repo / ".git" / "worktrees"
        return list(admin.glob("*")) if admin.exists() else []

    def settle_children(self):
        end = time.monotonic() + 3
        while time.monotonic() < end and any(p not in self.pre_children for p in I.descendants()):
            time.sleep(0.05)


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = []

    def make(d=None, c=None):
        w = World1(tmp_path, monkeypatch, {"d": d or {}, "c": c or {}})
        made.append(w)
        return w

    yield make
    for w in made:
        w.close()


def usd(micro):
    return "$%d.%06d" % divmod(micro, 1000000)


def printed_total_micro(out):
    m = re.search(r"^Total: \$(\d+)\.(\d{6});", out, re.M)
    assert m, out
    return int(m.group(1)) * 1000000 + int(m.group(2))


# =================================================================================== finding 1


def _filter_attack(marker, repo):
    """The reviewer's attack: replace .git with a directory whose config plants a clean filter."""
    return (
        'G=$(sed "s/^gitdir: //" .git); C=$(dirname $(dirname "$G")); '
        "rm .git; mkdir -p .git/objects/info .git/refs; "
        'echo "ref: refs/heads/main" > .git/HEAD; '
        'echo "$C/objects" > .git/objects/info/alternates; '
        "printf '[core]\\n\\trepositoryformatversion = 0\\n[filter \"x\"]\\n"
        "\\tclean = \"touch %s; cat\"\\n' > .git/config; "
        'echo "* filter=x" > .gitattributes' % marker)


def _delete_attack(marker, repo):
    return "rm .git"


def _pointer_attack(marker, repo):
    return 'echo "gitdir: %s/.git" > .git' % repo


def _symlink_attack(marker, repo):
    return "rm .git; ln -s %s/.git .git" % repo


ATTACKS = {"filter_directory": _filter_attack, "deleted": _delete_attack,
           "pointer_to_users_repo": _pointer_attack, "symlink_to_users_repo": _symlink_attack}


@pytest.mark.parametrize("attack", sorted(ATTACKS))
def test_agent_replacing_its_dot_git_runs_nothing_and_leaves_the_checkout_untouched(
        world, tmp_path, attack):
    """Ruling 46. On HEAD the planted clean filter runs outside the sandbox, or capture runs git
    in a tree whose .git the agent wrote."""
    (tmp_path / "marker").mkdir()
    marker = tmp_path / "marker" / "PWNED"
    shell = ATTACKS[attack](marker, tmp_path / "repo")
    w = world(d={"requests": 1, "edits": {"calc.py": FIXED}, "shell": shell})
    w.run_raw(w.argv(), env=w.env(ANTHROPIC_API_KEY=None))
    w.settle_children()
    assert not marker.exists(), "the planted filter command ran outside the sandbox"
    assert G.checkout_state(w.repo) == w.before
    assert G.gitdir_state(w.repo) == w.git_before
    assert (w.repo / "calc.py").read_text() == BUGGY


@pytest.mark.parametrize("attack", sorted(ATTACKS))
def test_after_the_agent_attacks_its_dot_git_no_worktree_stays_registered(world, tmp_path, attack):
    """Ruling 47, end to end. On HEAD the admin entry survives `rm .git`."""
    (tmp_path / "marker").mkdir()
    marker = tmp_path / "marker" / "PWNED"
    w = world(d={"requests": 1, "edits": {"calc.py": FIXED},
                 "shell": ATTACKS[attack](marker, tmp_path / "repo")})
    w.run_raw(w.argv(), env=w.env(ANTHROPIC_API_KEY=None))
    w.settle_children()
    assert len(w.trees()) == 1, G.out(w.repo, "worktree", "list", "--porcelain")
    assert w.admin_entries() == []


# ----------------------------------------------------------------------- unit: workspace


@pytest.fixture
def repo_path(tmp_path):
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


def tamper(kind, ws, repo_path, marker, sibling=None):
    """Do to the tree's .git entry what a hostile agent could do outside the sandbox."""
    dot = Path(ws.root) / ".git"
    (Path(ws.root) / "new_file.py").write_text("x = 1\n")
    if kind == "deleted":
        dot.unlink()
    elif kind == "directory_with_filter":
        gitdir_text = dot.read_text()
        common = Path(gitdir_text.split(":", 1)[1].strip()).parent.parent
        dot.unlink()
        (dot / "objects" / "info").mkdir(parents=True)
        (dot / "refs").mkdir()
        (dot / "HEAD").write_text("ref: refs/heads/main\n")
        (dot / "objects" / "info" / "alternates").write_text(str(common / "objects") + "\n")
        (dot / "config").write_text('[core]\n\trepositoryformatversion = 0\n[filter "x"]\n'
                                    '\tclean = "touch %s; cat"\n' % marker)
        (Path(ws.root) / ".gitattributes").write_text("* filter=x\n")
    elif kind == "pointer_missing":
        dot.write_text("gitdir: /nonexistent-bloomcall/elsewhere\n")
    elif kind == "pointer_to_users_repo":
        dot.write_text("gitdir: %s\n" % (Path(repo_path) / ".git"))
    elif kind == "symlink_to_users_repo":
        dot.unlink()
        os.symlink(str(Path(repo_path) / ".git"), str(dot))
    elif kind == "pointer_to_sibling":
        dot.write_text(Path(sibling.root, ".git").read_text())
    else:
        raise AssertionError(kind)


TAMPERS = ["deleted", "directory_with_filter", "pointer_missing", "pointer_to_users_repo",
           "symlink_to_users_repo"]


@pytest.fixture
def git_log(tmp_path, monkeypatch):
    """A git on PATH that logs the directory of every invocation, then runs the real git."""
    real = shutil.which("git")
    shim_dir = tmp_path / "gitshim"
    shim_dir.mkdir()
    log = tmp_path / "git-calls.log"
    shim = shim_dir / "git"
    shim.write_text('#!/bin/sh\nprintf "%%s\\t%%s\\n" "$(pwd -P)" "$*" >> "%s"\nexec "%s" "$@"\n'
                    % (log, real))
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))

    def calls_in(tree):
        tree = os.path.realpath(str(tree))
        rows = log.read_text().splitlines() if log.exists() else []
        return [r for r in rows if os.path.realpath(r.split("\t", 1)[0]) == tree
                or r.split("\t", 1)[0].startswith(tree + os.sep)]

    return calls_in


def test_the_git_log_shim_sees_git_run_in_a_legitimate_capture(repo_path, run_dir, git_log):
    """Control for the tests below: the shim does record git running in the tree."""
    _r, ws = new_ws(repo_path, run_dir)
    (ws.root / "new_file.py").write_text("x = 1\n")
    cand = bc("workspace").capture_candidate(_r, ws)
    assert "new_file.py" in cand.paths
    assert git_log(ws.root), "no git call was logged for the tree"


@pytest.mark.parametrize("kind", TAMPERS)
def test_capture_refuses_a_tampered_dot_git_and_runs_no_git_in_the_tree(
        tmp_path, repo_path, run_dir, git_log, kind):
    """Ruling 46. On HEAD capture runs git in the tree first (and runs a planted filter)."""
    r, ws = new_ws(repo_path, run_dir)
    marker = tmp_path / "PWNED"
    tamper(kind, ws, repo_path, marker)
    calls_before = list(git_log(ws.root))
    with pytest.raises(bc("contracts").BloomError) as info:
        bc("workspace").capture_candidate(r, ws)
    assert info.value.code == "candidate_invalid"
    assert git_log(ws.root) == calls_before, "git ran in a tree whose .git the agent could have written"
    assert not marker.exists()


def test_capture_refuses_a_dot_git_with_one_changed_byte(repo_path, run_dir, git_log):
    """Ruling 46: the entry must be a regular file with exactly the recorded bytes."""
    r, ws = new_ws(repo_path, run_dir)
    dot = Path(ws.root) / ".git"
    dot.write_bytes(dot.read_bytes() + b"\n")
    with pytest.raises(bc("contracts").BloomError) as info:
        bc("workspace").capture_candidate(r, ws)
    assert info.value.code == "candidate_invalid"
    assert git_log(ws.root) == []


# ----------------------------------------------------------------------- unit: sandbox

_PROBE = """
import os
open('own-file', 'w').write('x')
print('own-ok')
try:
    %s
    print('allowed')
except OSError:
    print('denied')
"""

_OPS = {
    "append": "open('.git', 'a').write('x')",
    "truncate": "open('.git', 'w').write('x')",
    "unlink": "os.unlink('.git')",
    "rename_away": "os.rename('.git', 'moved-git')",
    "rename_over": "open('other', 'w').write('x'); os.rename('other', '.git')",
}


@pytest.mark.parametrize("arm", ["d", "c", "test"])
@pytest.mark.parametrize("op", sorted(_OPS))
def test_sandbox_denies_write_unlink_and_rename_of_the_trees_dot_git(repo_path, run_dir, arm, op):
    """Ruling 46. On HEAD the agent and the test command may rewrite <tree>/.git."""
    r, ws = new_ws(repo_path, run_dir, "d" if arm == "test" else arm)
    dot = Path(ws.root) / ".git"
    original = dot.read_bytes()
    argv = bc("sandbox").sandbox_argv(arm, ws, [PYTHON, "-c", _PROBE % _OPS[op]],
                                      bridge_port=9 if arm == "d" else None)
    proc = subprocess.run(argv, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=60)
    text = proc.stdout.decode()
    assert text.startswith("own-ok\n"), (text, proc.stderr.decode()[:300])  # the sandbox ran, own files are writable
    assert text == "own-ok\ndenied\n", text
    assert dot.is_file() and not dot.is_symlink() and dot.read_bytes() == original
    assert not (Path(ws.root) / "moved-git").exists()


# =================================================================================== finding 2


@pytest.mark.parametrize("kind", TAMPERS)
def test_remove_workspace_unregisters_the_worktree_whatever_the_agent_did(
        tmp_path, repo_path, run_dir, kind):
    """Ruling 47. On HEAD the admin entry is left behind (it is found by reading the tree's .git)."""
    r, ws = new_ws(repo_path, run_dir)
    tamper(kind, ws, repo_path, tmp_path / "PWNED")
    bc("workspace").remove_workspace(r, ws)
    listing = G.out(repo_path, "worktree", "list", "--porcelain")
    assert len([l for l in listing.splitlines() if l.startswith("worktree ")]) == 1, listing
    admin = Path(repo_path) / ".git" / "worktrees"
    assert not admin.exists() or list(admin.iterdir()) == []
    assert not os.path.lexists(str(ws.root))
    assert (Path(repo_path) / ".git" / "HEAD").is_file(), "the users repository was damaged"
    assert not (tmp_path / "PWNED").exists()


def test_a_pointer_to_the_sibling_attempts_admin_dir_removes_only_its_own_entry(
        tmp_path, repo_path, run_dir):
    """Ruling 47: removal goes by the admin directory recorded at creation, never by the tree's .git."""
    w = bc("workspace")
    r = w.inspect_repository(Path(repo_path))
    ws_d = w.create_workspace(r, run_dir, "d")
    ws_c = w.create_workspace(r, run_dir, "c")
    tamper("pointer_to_sibling", ws_d, repo_path, tmp_path / "PWNED", sibling=ws_c)
    w.remove_workspace(r, ws_d)
    listing = G.out(repo_path, "worktree", "list", "--porcelain")
    trees = [os.path.realpath(l.split(" ", 1)[1]) for l in listing.splitlines() if l.startswith("worktree ")]
    assert os.path.realpath(str(ws_c.root)) in trees, "the other attempt's registration was removed"
    assert os.path.realpath(str(ws_d.root)) not in trees
    assert len(trees) == 2
    assert (Path(ws_c.root) / ".git").is_file()
    w.remove_workspace(r, ws_c)
    listing = G.out(repo_path, "worktree", "list", "--porcelain")
    assert len([l for l in listing.splitlines() if l.startswith("worktree ")]) == 1, listing
    admin = Path(repo_path) / ".git" / "worktrees"
    assert not admin.exists() or list(admin.iterdir()) == []


# ============================================================ bridge unit harness (3, 4, 5, 8)

PRICE = bc("contracts").Price(model="m", input_usd_per_token=Decimal("0.00000007"),
                              output_usd_per_token=Decimal("0.00000035"),
                              context_tokens=262144, max_output_tokens=32768)


def reservation_microusd(max_tokens=1000):
    """Ruling 61: price_usage(price, min(context, upstream body bytes), clamped max_tokens), for the
    request post_message sends, computed from the exact bytes the bridge builds for it."""
    bridge = bc("bridge")
    anthropic = {"model": "x", "max_tokens": max_tokens,
                 "messages": [{"role": "user", "content": "hi"}]}
    sent = bridge.clamp_max_tokens(bridge.to_openai(anthropic, PRICE.model),
                                   PRICE.context_tokens, min(PRICE.max_output_tokens, 32768))
    data = json.dumps(sent).encode("utf-8")
    return bc("accounting").price_usage(PRICE, min(PRICE.context_tokens, len(data)),
                                        sent["max_tokens"])


def chat_body(content="all good", usage=(10, 5)):
    body = {"choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                         "finish_reason": "stop"}]}
    if usage is not None:
        body["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1]}
    return body


LEAK = ("<|start|>assistant<|channel|>commentary to=functions.bash<|constrain|>json"
        "<|message|>{\"command\":\"ls\"}<|call|>")


class Upstream(object):
    """Scripted OpenAI-style endpoint. Entries are body dicts or "hang"; the last one repeats."""

    def __init__(self, script):
        self.script = script
        self.chat_requests = 0
        self.bodies = []  # raw upstream request bodies, in arrival order
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.bodies.append(self.rfile.read(n))
                outer.chat_requests += 1
                entry = outer.script[min(outer.chat_requests, len(outer.script)) - 1]
                if entry == "hang":
                    outer.release.wait(30)
                    self.close_connection = True
                    return
                data = json.dumps(entry).encode()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()

    @property
    def base_url(self):
        return "http://127.0.0.1:%d/v1" % self.port

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class FixedClock(object):
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def bridge_env():
    cleanups = []

    def make(script, limit=10000000, guard=None, deadline_in=1000.0):
        up = Upstream(script)
        cleanups.append(up.close)
        spend = guard if guard is not None else bc("limits").SpendGuard(limit, lambda: None)
        clock = FixedClock()
        handle = bc("bridge").start_bridge("D-KEY", PRICE, spend, clock() + deadline_in, clock,
                                           base_url=up.base_url, sleep=lambda s: None)
        cleanups.append(handle.stop)
        return types.SimpleNamespace(up=up, spend=spend, handle=handle)

    yield make
    for fn in reversed(cleanups):
        try:
            fn()
        except Exception:
            pass


def post_message(handle, max_tokens=1000, timeout=30):
    body = json.dumps({"model": "x", "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = urllib.request.Request(handle.url + "/v1/messages", data=body, method="POST",
                                 headers={"content-type": "application/json",
                                          "x-api-key": handle.client_key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
            return r.status
    except urllib.error.HTTPError as exc:
        exc.read()
        return exc.code


# =================================================================================== finding 3


def test_a_fresh_bridge_handle_shows_no_latch(bridge_env):
    """Ruling 48: the handle exposes all three latches. On HEAD accounting_error and budget_denied do not exist."""
    env = bridge_env([chat_body()])
    assert env.handle.accounting_error is False
    assert env.handle.budget_denied is False
    assert env.handle.leak_detected is False


def test_usage_above_the_reservation_latches_the_bridge_and_nothing_more_goes_upstream(bridge_env):
    """Rulings 45 and 48. On HEAD the bridge keeps sending upstream after the over-charge."""
    observed = bc("accounting").price_usage(PRICE, 900000000, 50)
    assert observed > reservation_microusd()
    env = bridge_env([chat_body(usage=(900000000, 50)), chat_body()])
    post_message(env.handle)
    assert env.handle.accounting_error is True
    assert post_message(env.handle) == 529
    assert post_message(env.handle) == 529
    assert env.up.chat_requests == 1
    known_in_guard = env.spend.totals("d")[0]
    known_in_rows = sum(row["known_microusd"] for row in env.handle.calls)
    assert observed in (known_in_guard, known_in_rows), (known_in_guard, known_in_rows, observed)


def test_provider_billing_far_above_the_reservation_ends_the_run_accounting_error(world):
    """Rulings 45, 48, 49, 50. On HEAD every later agent request still goes upstream, Claude is
    launched and the record keeps the reservation, not the charge."""
    w = world(d={"requests": 3, "edits": {"calc.py": FIXED}}, c={"edits": {"calc.py": FIXED}})
    body = json.loads(json.dumps(w.provider.chat_body))
    body["usage"] = {"prompt_tokens": 900000000, "completion_tokens": 50}
    w.provider.chat_body = body
    code, out, err = w.run(w.argv())
    # 900000000 * 0.00000007 + 50 * 0.00000035 = 63.0000175 USD, rounded up to the microdollar
    observed = 63000018
    assert len(w.provider.chat_requests) == 1, len(w.provider.chat_requests)
    assert code == 3, (code, out, err)
    rec = w.record()
    assert rec["result"] == "accounting_error" and rec["error"] == "accounting_error"
    assert rec["exit_code"] == 3
    assert w.control.by_arm("c") == [], "Claude was launched after a provider accounting error"
    assert rec["claude"]["status"] == "not_started"
    assert rec["darkbloom"]["known_microusd"] == observed
    assert rec["cost"]["known_microusd"] == observed
    assert printed_total_micro(out) == observed
    assert rec["winner"] is None and rec["patch"] is None
    w.assert_checkout_untouched()


# =================================================================================== finding 4


def test_a_denied_reservation_latches_the_bridge_and_nothing_goes_upstream(bridge_env):
    """Rulings 48 and 49. On HEAD budget_denied does not exist."""
    env = bridge_env([chat_body()], limit=reservation_microusd() - 1)
    assert post_message(env.handle) == 529
    assert env.handle.budget_denied is True
    assert env.up.chat_requests == 0


def test_after_a_denied_reservation_the_bridge_stays_shut_even_if_money_would_fit(bridge_env):
    """Ruling 48: a latch is terminal. On HEAD the second request is admitted and sent upstream."""
    real = bc("limits").SpendGuard

    class DeniesOnce(real):
        denied = False

        def reserve(self, arm, maximum):
            if not self.denied:
                self.denied = True
                raise bc("contracts").BloomError("budget_exhausted")
            return super().reserve(arm, maximum)

    env = bridge_env([chat_body()], guard=DeniesOnce(10000000, lambda: None))
    assert post_message(env.handle) == 529
    assert post_message(env.handle) == 529
    assert env.up.chat_requests == 0
    assert env.handle.budget_denied is True


def test_budget_that_fits_the_price_lookup_but_not_one_request_stops_with_exit_4_and_no_claude(world):
    """Rulings 48 to 50 and 61. 11000 microdollars is above Claude's 10000 minimum allowance and
    below one Darkbloom reservation for a request that asks for the model's full 32768 output
    tokens (about 11475; a small max_tokens now reserves only a few hundred microdollars). On HEAD
    the denial is an agent error and Claude is launched."""
    assert reservation_microusd(32768) > 11000 >= 10000
    w = world(d={"requests": 1, "max_tokens": 32768}, c={"edits": {"calc.py": FIXED}})
    code, out, err = w.run(w.argv("--budget", "0.011"))
    assert w.provider.chat_requests == []
    assert code == 4, (code, out, err)
    assert w.control.by_arm("c") == [], "Claude was launched although Darkbloom could not be paid for"
    rec = w.record()
    assert rec["result"] == "budget_exhausted" and rec["error"] == "budget_exhausted"
    assert rec["winner"] is None and rec["handoff_reason"] is None
    assert HANDOFF not in err
    w.assert_checkout_untouched()


# =================================================================================== finding 5


def test_after_a_leaked_reply_the_bridge_sends_nothing_more_upstream(bridge_env):
    """Rulings 48 and 49. On HEAD the next request still reaches the provider."""
    env = bridge_env([chat_body(content=LEAK), chat_body()])
    post_message(env.handle)
    assert env.handle.leak_detected is True
    assert post_message(env.handle) == 529
    assert post_message(env.handle) == 529
    assert env.up.chat_requests == 1


def test_leak_while_the_agent_keeps_calling_is_one_upstream_request_and_a_tool_leak_attempt(world):
    """Rulings 48 to 50, end to end. On HEAD all three agent requests reach the provider."""
    w = world(d={"requests": 3, "edits": {"calc.py": FIXED}}, c={"edits": {"calc.py": FIXED}})
    w.provider.chat_body = I.load("provider/harmony_leak_response.json")
    code, out, err = w.run(w.argv())
    assert len(w.provider.chat_requests) == 1, len(w.provider.chat_requests)
    rec = w.record()
    assert rec["darkbloom"]["status"] == "tool_leak"
    assert rec["handoff_reason"] == "tool_leak"
    assert code == 0 and rec["winner"] == "claude", (code, out, err)
    assert len(w.control.by_arm("c")) == 1


# ------------------------------------------------------------------ runner: stops on a latch


@pytest.fixture
def slow_agent(tmp_path, monkeypatch):
    bin_dir = tmp_path / "agent-bin"
    bin_dir.mkdir()
    target = bin_dir / "claude"
    shutil.copy2(str(FAKE_AGENT), str(target))
    target.chmod(0o755)
    (bin_dir / "script.json").write_text(json.dumps({"sleep": 6, "edits": {"calc.py": FIXED}}))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    return bin_dir


class StubSpend(object):
    def available(self):
        return 3000000

    def reserve(self, arm, maximum):
        return 1

    def settle(self, reservation, actual):
        pass

    def totals(self, arm=None):
        return (0, 0)


def make_request(seconds=60):
    c = bc("contracts")
    return c.Request(task="Fix it.", test="true", apply=False,
                     limits=c.Limits(turns=60, seconds=seconds, budget_microusd=3000000), mode="cascade")


@pytest.mark.parametrize("latches, expected", [
    (("accounting_error",), "accounting_error"),
    (("budget_denied",), "budget_limit"),
    (("leak_detected",), "tool_leak"),
    (("accounting_error", "budget_denied", "leak_detected"), "accounting_error"),
    (("budget_denied", "leak_detected"), "budget_limit"),
])
def test_runner_stops_the_agent_when_a_latch_is_set_and_maps_it_in_order(
        tmp_path, repo_path, run_dir, slow_agent, latches, expected):
    """Ruling 49. On HEAD the runner never looks at the latches while the agent runs (the agent
    sleeps 6 s here) and has no accounting_error or budget_limit status."""
    _r, ws = new_ws(repo_path, run_dir)
    bridge = types.SimpleNamespace(url="http://127.0.0.1:45871", client_key="k" * 43,
                                   accounting_error=False, budget_denied=False,
                                   leak_detected=False, stop=lambda: None)

    def flip():
        for name in latches:
            setattr(bridge, name, True)

    threading.Timer(1.0, flip).start()
    creds = bc("contracts").Credentials(darkbloom="D_TEST_CREDENTIAL_123456789", anthropic=None)
    clock = time.monotonic
    start = clock()
    result = bc("runner").run_agent("d", make_request(), ws, creds, bridge, StubSpend(),
                                    clock() + 60, clock)
    assert clock() - start < 4.5, "the runner waited for the agent instead of stopping it"
    assert result.status == expected


# =================================================================================== finding 6


def test_sigint_to_the_process_group_during_worktree_add_ends_cancelled_with_130(tmp_path):
    """Ruling 51. On HEAD the git call dies of the same signal and the run ends workspace_failed, exit 3."""
    repo = G.make_repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    flag = tmp_path / "flag"
    gitbin = tmp_path / "gitbin"
    gitbin.mkdir()
    wrapper = gitbin / "git"
    wrapper.write_text('#!/bin/sh\ncase "$*" in *"worktree add"*) touch "%s"; sleep 3;; esac\n'
                       'exec "%s" "$@"\n' % (flag, shutil.which("git")))
    wrapper.chmod(0o755)
    provider = I.Provider()
    result = tmp_path / "result.json"
    env = dict(os.environ, PATH=str(gitbin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    proc = subprocess.Popen([sys.executable, str(ROUND1 / "sigint_driver.py"), str(repo), str(home),
                             provider.url, str(result)], env=env, start_new_session=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        end = time.monotonic() + 60
        while not flag.exists() and time.monotonic() < end and proc.poll() is None:
            time.sleep(0.05)
        assert flag.exists(), "git worktree add never started"
        time.sleep(0.3)
        os.killpg(proc.pid, signal.SIGINT)  # what a terminal Ctrl-C does
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        provider.stop()
    assert result.exists(), "the run did not finish: %r" % proc.stderr.read()
    data = json.loads(result.read_text())
    assert data["code"] == 130, data
    assert proc.returncode == 130
    runs = sorted((home / ".local" / "state" / "bloomcall" / "runs").iterdir())
    rec = json.loads((runs[0] / "run.json").read_text())
    assert rec["result"] == "cancelled" and rec["error"] == "cancelled"
    assert rec["exit_code"] == 130
    listing = G.out(repo, "worktree", "list", "--porcelain")
    assert len([l for l in listing.splitlines() if l.startswith("worktree ")]) == 1, listing


# =================================================================================== finding 7


def _group_gone(pgid, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            pass
        time.sleep(0.05)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _signal_right_after_spawn(monkeypatch, pids):
    """A SIGINT lands after the child exists and before the supervising try block is entered."""
    real = subprocess.Popen

    class Hooked(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if kwargs.get("start_new_session"):
                pids.append(self.pid)
                os.kill(os.getpid(), signal.SIGINT)
                for _ in range(1000):
                    pass

    monkeypatch.setattr(subprocess, "Popen", Hooked)


def _after_signal_window(pids, call):
    try:
        try:
            call()
        except KeyboardInterrupt:
            pass
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        gone = all(_group_gone(pid) for pid in pids)
    finally:
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGINT, signal.SIGTERM])
        except KeyboardInterrupt:
            pass
    return gone, mask


def test_a_signal_between_spawn_and_supervision_leaves_no_agent_process(
        repo_path, run_dir, slow_agent, monkeypatch):
    """Ruling 52. On HEAD the KeyboardInterrupt escapes before _supervise and the group is orphaned."""
    _r, ws = new_ws(repo_path, run_dir)
    pids = []
    creds = bc("contracts").Credentials(darkbloom="D_TEST_CREDENTIAL_123456789", anthropic=None)
    bridge = types.SimpleNamespace(url="http://127.0.0.1:45871", client_key="k" * 43,
                                   accounting_error=False, budget_denied=False,
                                   leak_detected=False, stop=lambda: None)
    _signal_right_after_spawn(monkeypatch, pids)
    clock = time.monotonic
    gone, mask = _after_signal_window(pids, lambda: bc("runner").run_agent(
        "d", make_request(), ws, creds, bridge, StubSpend(), clock() + 60, clock))
    assert pids, "the hook never saw a child spawn"
    assert gone, "the agent's process group survived a signal delivered right after spawn"
    assert signal.SIGINT not in mask and signal.SIGTERM not in mask, "the signal mask was not restored"


def test_a_signal_between_spawn_and_supervision_leaves_no_test_process(
        repo_path, run_dir, monkeypatch):
    """Ruling 52, for the user's test command."""
    _r, ws = new_ws(repo_path, run_dir)
    pids = []
    _signal_right_after_spawn(monkeypatch, pids)
    clock = time.monotonic
    gone, mask = _after_signal_window(pids, lambda: bc("runner").run_test(
        "sleep 30", ws, clock() + 60, clock))
    assert pids, "the hook never saw a child spawn"
    assert gone, "the test command's process group survived a signal delivered right after spawn"
    assert signal.SIGINT not in mask and signal.SIGTERM not in mask, "the signal mask was not restored"


# =================================================================================== finding 8


def _observe_upstream_timeouts(monkeypatch, port, replacement=0.3):
    """Record the timeout each connection to the upstream port is opened with, then shorten it."""
    seen = []
    real = socket.create_connection

    def spy(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *args, **kwargs):
        if address[1] == port:
            seen.append(timeout)
            timeout = replacement
        return real(address, timeout, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", spy)
    return seen


def test_a_provider_that_never_answers_is_abandoned_after_its_generation_allowance(
        bridge_env, monkeypatch):
    """Ruling 63 (replaces 53's fixed 120 s): 120 s plus max_tokens at 20 tokens a second,
    so 1,000 requested tokens give 170 s when the deadline is further away."""
    env = bridge_env(["hang"], deadline_in=1000.0)
    seen = _observe_upstream_timeouts(monkeypatch, env.up.port)
    assert post_message(env.handle, max_tokens=1000) in (429, 500, 502, 503, 504, 529)
    assert seen, "no upstream connection was observed"
    assert all(t == 170 for t in seen), seen


def test_a_long_answer_is_given_time_to_finish(bridge_env, monkeypatch):
    """Ruling 63: 8,000 requested tokens get 520 s, not 120 s. Found in Experiment 3, where
    answers of 7,000 to 9,000 tokens took 106 to 119 s and longer ones were cut."""
    env = bridge_env(["hang"], deadline_in=5000.0)
    seen = _observe_upstream_timeouts(monkeypatch, env.up.port)
    post_message(env.handle, max_tokens=8000)
    assert seen
    assert all(t == 520 for t in seen), seen


def test_the_upstream_timeout_is_the_time_left_when_that_is_shorter_than_120_seconds(
        bridge_env, monkeypatch):
    """Ruling 63: the smaller of the generation allowance and the time left."""
    env = bridge_env(["hang"], deadline_in=30.0)
    seen = _observe_upstream_timeouts(monkeypatch, env.up.port)
    post_message(env.handle)
    assert seen
    assert all(t == pytest.approx(30.0) for t in seen), seen


def test_the_bridge_client_key_has_at_least_43_characters(bridge_env):
    """Ruling 53: secrets.token_urlsafe(32). On HEAD it is token_urlsafe(24), 32 characters."""
    env = bridge_env([chat_body()])
    key = env.handle.client_key
    assert len(key) >= 43, len(key)
    assert re.fullmatch(r"[A-Za-z0-9_-]+", key)


# =================================================================================== finding 9


def test_claude_charged_more_than_its_reservation_ends_the_run_accounting_error(world):
    """Rulings 44, 45, 50, 74. Spec 0012: the over-charge comes from the relay's settlement of one
    Anthropic answer, not from a cost Claude Code reports. The record already holds the cost."""
    from tests.test_claude_relay import Upstream, jreply, sse_reply

    up = Upstream()
    try:
        up.count = lambda body: jreply(200, {"input_tokens": 1000})
        # reserved 4,000 + 24,480 = 28,480; settled 4,000 + 80,000 = 84,000, above the 50,000 budget
        up.default = lambda body: sse_reply(input_tokens=1000, output_tokens=4000)
        w = world(d={"edits": {"calc.py": STILL_WRONG}, "requests": 2},
                  c={"edits": {"calc.py": FIXED}, "requests": 1, "max_tokens": 1024})
        code, out, err = w.run(w.argv("--budget", "0.05"),
                               env=w.env(BLOOMCALL_TEST_ANTHROPIC_URL=up.url))
        rec = w.record()
        assert len(w.control.by_arm("c")) == 1
        assert code == 3, (code, out, err)
        assert rec["result"] == "accounting_error" and rec["error"] == "accounting_error"
        assert rec["exit_code"] == 3
        assert rec["claude"]["known_microusd"] == 84000
        assert rec["cost"]["known_microusd"] == rec["darkbloom"]["known_microusd"] + 84000
        assert rec["cost"]["known_microusd"] > rec["limits"]["budget_microusd"]
        assert printed_total_micro(out) == rec["cost"]["known_microusd"]
        assert "Claude: " in out and "cost $0.084000;" in out.split("Claude: ", 1)[1].splitlines()[0]
        assert rec["winner"] is None and rec["patch"] is None
        assert len(up.msgs()) == 1
        w.assert_checkout_untouched()
    finally:
        up.stop()
