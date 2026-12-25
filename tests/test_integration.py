"""Offline end to end tests: the real command through the real modules (spec 0009 section 4, RULINGS 43).

bloomcall.cli.main runs with services=None, so production_services() wires the real workspace,
runner, sandbox, bridge, records and cascade. Two things are fake: the claude executable
(tests/fixtures/integration/claude wrapping the scripted tests/fixtures/agent/claude) and
Darkbloom's HTTP API (a scripted loopback server). The seam under test, which production code
must provide and nothing more: when the env passed to main holds BLOOMCALL_TEST_DARKBLOOM_URL,
the bridge and the price fetch use it as base_url and the run record carries
"test_endpoint": true.

The fake claude cannot write outside its workspace, so it reports every launch, its argv and
its environment to the test over a Unix socket, and receives its script in the reply.
"""
import importlib
import importlib.util
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
_spec = importlib.util.spec_from_file_location("bloomcall_test_gitrepo", str(FIXTURES / "git" / "gitrepo.py"))
G = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(G)

D_KEY = "sk-dark-INTEG-SENTINEL-5c1f9a2e"
C_KEY = "sk-ant-INTEG-SENTINEL-8b2e7d41"
HANDOFF = "bloomcall: handing off to Claude: "
MISSING_NOTICE = "bloomcall: ANTHROPIC_API_KEY is missing; running Darkbloom only.\n"
TEST_CMD = "PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -q"
TASK = "Fix add so it returns the sum."

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
STILL_WRONG = "def add(a, b):\n    return a * b\n"
REPO_FILES = {
    "calc.py": BUGGY,
    "test_calc.py": ("import unittest\nfrom calc import add\n\n\nclass T(unittest.TestCase):\n"
                     "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"),
    "README.md": "# calc\n",
}


def load(name):
    return json.loads((FIXTURES / name).read_text())


def bc(name):
    return importlib.import_module("bloomcall." + name)


# ---------------------------------------------------------------- scripted Darkbloom


class Provider(object):
    """Loopback stand-in for Darkbloom: /v1/models and /v1/chat/completions."""

    def __init__(self):
        self.models = load("integration/models.json")
        self.chat_body = load("provider/prose_response.json")
        self.chat_requests = []  # (headers dict, parsed body)
        self.model_requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path.split("?")[0] == "/v1/models":
                    outer.model_requests += 1
                    self._send(200, outer.models)
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                if self.path.split("?")[0] == "/v1/chat/completions":
                    outer.chat_requests.append((dict(self.headers), json.loads(raw.decode())))
                    self._send(200, outer.chat_body)
                else:
                    self._send(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/v1" % self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# ------------------------------------------------------------- scripted claude launches


class Control(object):
    """Unix socket the fake claude reports to; hands each launch its script."""

    def __init__(self, path, scripts, sentinels):
        self.scripts = scripts  # {"d": script, "c": script}
        self.sentinels = sentinels
        self.launches = []  # one dict per launch: arm, argv, cwd, env
        self.finishes = []
        self.leaks = []  # (file, sentinel) found in an attempt's workspace while the agent was alive
        self.scanned = 0
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                msg = json.loads(self.rfile.readline().decode())
                reply = {}
                if msg["event"] == "launch":
                    outer.launches.append(msg)
                    reply = outer.scripts.get(msg["arm"], {})
                else:
                    outer.finishes.append(msg)
                    outer.scan(msg["base"])
                self.wfile.write((json.dumps(reply) + "\n").encode())

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(path, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def scan(self, base):
        """Look for key bytes in an attempt's directories. The fake agent's own environment
        record is the one file that legitimately holds the Claude key, so it is skipped."""
        for dirpath, _dirs, files in os.walk(base):
            for name in files:
                p = os.path.join(dirpath, name)
                if name == "agent-record.json":
                    continue
                try:
                    data = open(p, "rb").read()
                except OSError:
                    continue
                self.scanned += 1
                for key in self.sentinels:
                    if key.encode() in data:
                        self.leaks.append((p, key))

    def by_arm(self, arm):
        return [m for m in self.launches if m["arm"] == arm]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# ------------------------------------------------------------------------- the world


def descendants():
    """pid -> command for every descendant of this process, from one ps listing."""
    proc = subprocess.Popen(["/bin/ps", "-axo", "pid=,ppid=,command="], stdout=subprocess.PIPE)
    text = proc.communicate()[0].decode(errors="replace")
    parent_of, cmd = {}, {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        pid, ppid = int(parts[0]), int(parts[1])
        parent_of[pid] = ppid
        cmd[pid] = parts[2] if len(parts) > 2 else ""
    mine = set()
    changed = True
    while changed:
        changed = False
        for pid, ppid in parent_of.items():
            if pid != proc.pid and pid not in mine and (ppid == os.getpid() or ppid in mine):
                mine.add(pid)
                changed = True
    return {pid: cmd[pid] for pid in mine}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class World(object):
    def __init__(self, tmp_path, monkeypatch, scripts):
        self.tmp = tmp_path
        self.repo = G.make_repo(tmp_path / "repo", REPO_FILES)
        self.home = tmp_path / "home"
        self.home.mkdir(mode=0o700)
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.provider = Provider()
        # On Linux the sandbox gives the agent a private /tmp (RULINGS 91), so the fake agent's
        # control socket lives outside /tmp there, as tests/test_linux_sandbox.py does.
        sockdir = tempfile.mkdtemp(prefix="bcint", dir="/var/tmp" if sys.platform.startswith("linux") else None)
        self.sockdir = sockdir
        self.control = Control(os.path.join(sockdir, "c.sock"), scripts, [D_KEY, C_KEY])
        shutil.copy(str(FIXTURES / "integration" / "claude"), str(self.bin / "claude"))
        shutil.copy(str(FIXTURES / "agent" / "claude"), str(self.bin / "fake_agent.py"))
        (self.bin / "config.json").write_text(json.dumps({"socket": os.path.join(sockdir, "c.sock")}))
        self.path = str(self.bin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")
        if sys.platform.startswith("linux"):
            # RULINGS 98 hides /var/tmp, so the control socket's directory goes on PATH: tool
            # directories are the one thing the Linux sandbox binds back read-only.
            self.path = sockdir + os.pathsep + self.path
        # The runner and the sandbox read the process environment, not the env handed to main.
        monkeypatch.setenv("PATH", self.path)
        for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "DARKBLOOM_API_KEY", "HEARTH_API_KEY_FILE"):
            monkeypatch.delenv(name, raising=False)
        # Nothing in these tests may leave the machine, whatever the code under test does.
        import socket

        real_getaddrinfo = socket.getaddrinfo

        def loopback_only(host, *a, **kw):
            if host not in ("127.0.0.1", "localhost", "::1"):
                raise OSError("test refuses non-loopback host %r" % (host,))
            return real_getaddrinfo(host, *a, **kw)

        monkeypatch.setattr(socket, "getaddrinfo", loopback_only)
        self.spies = []
        real = bc("cascade").SpendGuard

        spies = self.spies

        class SpyGuard(real):
            def __init__(self, *a, **kw):
                real.__init__(self, *a, **kw)
                spies.append(self)

        monkeypatch.setattr(bc("cascade"), "SpendGuard", SpyGuard)
        self.before = G.checkout_state(self.repo)
        self.pre_children = set(descendants())
        self.result = None

    def env(self, **changes):
        env = {"HOME": str(self.home), "PATH": self.path, "DARKBLOOM_API_KEY": D_KEY,
               "ANTHROPIC_API_KEY": C_KEY, "BLOOMCALL_TEST_DARKBLOOM_URL": self.provider.url}
        for k, v in changes.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return env

    def run(self, argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        code = bc("cli").main(list(argv), cwd=self.repo, env=self.env() if env is None else env,
                              stdout=out, stderr=err, services=None)
        self.result = (code, out.getvalue(), err.getvalue())
        self.assert_no_leftovers()
        return self.result

    def argv(self, *extra):
        return list(extra) + ["--test", TEST_CMD, TASK]

    def run_dirs(self):
        root = self.home / ".local" / "state" / "bloomcall" / "runs"
        return sorted(root.iterdir()) if root.is_dir() else []

    def record(self):
        dirs = self.run_dirs()
        assert len(dirs) == 1, dirs
        return json.loads((dirs[0] / "run.json").read_text())

    def assert_no_leftovers(self):
        """Ruling: no registered worktree, no child process, however the run ended."""
        listing = G.out(self.repo, "worktree", "list", "--porcelain")
        trees = [l for l in listing.splitlines() if l.startswith("worktree ")]
        assert len(trees) == 1, listing
        admin = self.repo / ".git" / "worktrees"
        assert not admin.exists() or not list(admin.glob("*")), list(admin.glob("*"))
        for finish in self.control.finishes:
            if finish.get("child"):
                end = time.monotonic() + 3
                while alive(finish["child"]) and time.monotonic() < end:
                    time.sleep(0.05)
                assert not alive(finish["child"]), "grandchild %s survived" % finish["child"]
        end = time.monotonic() + 3
        extra = {}
        while time.monotonic() < end:
            extra = {p: c for p, c in descendants().items() if p not in self.pre_children}
            if not extra:
                break
            time.sleep(0.05)
        assert extra == {}, "child processes survive: %r" % extra

    def assert_checkout_untouched(self):
        assert G.checkout_state(self.repo) == self.before

    def close(self):
        self.control.stop()
        self.provider.stop()
        shutil.rmtree(self.sockdir, ignore_errors=True)


@pytest.fixture
def make_world(tmp_path, monkeypatch):
    worlds = []

    def make(d=None, c=None):
        w = World(tmp_path, monkeypatch, {"d": d or {}, "c": c or {}})
        worlds.append(w)
        return w

    yield make
    for w in worlds:
        w.close()


def the_claude_budget_flag(launch):
    argv = launch["argv"]
    assert "--max-budget-usd" in argv, argv
    return argv[argv.index("--max-budget-usd") + 1]


def micro_string(micro):
    return "%d.%06d" % divmod(micro, 1000000)


# ------------------------------------------------------------------------------ tests


def test_green_darkbloom_attempt_never_starts_claude(make_world):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1, "child": True})
    code, out, err = w.run(w.argv())
    assert code == 0, (out, err)
    assert len(w.control.by_arm("d")) == 1
    assert w.control.by_arm("c") == []
    rec = w.record()
    run_dir = w.run_dirs()[0]
    patch = (run_dir / "change.patch").read_bytes()
    assert b"calc.py" in patch and b"+    return a + b" in patch
    w.assert_checkout_untouched()
    assert "Result: resolved by Darkbloom\n" in out
    assert "Patch: ~/.local/state/bloomcall/runs/%s/change.patch\n" % run_dir.name in out
    assert "Record: ~/.local/state/bloomcall/runs/%s/run.json\n" % run_dir.name in out
    assert rec["winner"] == "darkbloom" and rec["result"] == "resolved" and rec["exit_code"] == 0
    assert rec["state"] == "finished" and rec["cleanup"] == "complete"
    assert rec["claude"]["status"] == "not_started"
    assert rec["darkbloom"]["test"]["status"] == "passed"
    assert rec["test_endpoint"] is True
    assert HANDOFF not in err
    assert w.control.finishes[0]["child"] is not None, "the scripted grandchild never started"


def test_red_darkbloom_hands_off_and_claude_fixes(make_world):
    w = make_world(d={"edits": {"calc.py": STILL_WRONG}, "requests": 2},
                   c={"edits": {"calc.py": FIXED}, "cost": 0.004})
    code, out, err = w.run(w.argv())
    assert code == 0, (out, err)
    assert len(w.control.by_arm("d")) == 1 and len(w.control.by_arm("c")) == 1
    rec = w.record()
    assert rec["winner"] == "claude" and rec["handoff_reason"] == "tests_failed"
    assert rec["darkbloom"]["status"] == "tests_failed" and rec["claude"]["status"] == "accepted"
    assert "Result: resolved by Claude\n" in out
    assert err.count(HANDOFF) == 1 and HANDOFF + "tests failed.\n" in err
    claude_flag = the_claude_budget_flag(w.control.by_arm("c")[0])
    assert len(w.spies) == 1
    guard = w.spies[0]
    assert hasattr(guard, "claude_budget_microusd"), "the cascade never set spend.claude_budget_microusd (ruling 43)"
    assert claude_flag == micro_string(guard.claude_budget_microusd)
    # Independently: the cascade allows the whole remaining budget after Darkbloom's known spend.
    spent = rec["darkbloom"]["known_microusd"] + rec["darkbloom"]["unknown_microusd"]
    assert claude_flag == micro_string(rec["limits"]["budget_microusd"] - spent)
    # The agent's own reported cost is not what is charged: only relay rows are, and it sent none.
    assert rec["claude"]["known_microusd"] == 0 and rec["claude"]["calls"] == []
    w.assert_checkout_untouched()


def test_apply_changes_the_checkout_to_match_the_patch(make_world):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    code, out, err = w.run(w.argv("--apply"))
    assert code == 0, (out, err)
    assert (w.repo / "calc.py").read_text() == FIXED
    assert (w.repo / "test_calc.py").read_text() == REPO_FILES["test_calc.py"]
    patch = w.run_dirs()[0] / "change.patch"
    assert G.git(w.repo, "apply", "--reverse", "--check", str(patch), check=False).returncode == 0
    assert G.out(w.repo, "status", "--porcelain") == "M calc.py"
    assert "Applied: yes\n" in out and "bloomcall: applying the winning patch.\n" in err
    rec = w.record()
    assert rec["patch"]["applied"] is True and rec["apply_requested"] is True
    assert G.out(w.repo, "rev-parse", "HEAD") == w.before["head"]


def test_no_anthropic_key_red_darkbloom_ends_with_one_notice(make_world):
    w = make_world(d={"edits": {"calc.py": STILL_WRONG}, "requests": 1})
    code, out, err = w.run(w.argv(), env=w.env(ANTHROPIC_API_KEY=None))
    assert code == 1, (out, err)
    assert err.count(MISSING_NOTICE) == 1
    assert HANDOFF not in err
    assert len(w.control.by_arm("d")) == 1 and w.control.by_arm("c") == []
    rec = w.record()
    assert rec["mode"] == "darkbloom_only" and rec["result"] == "unresolved" and rec["winner"] is None
    assert rec["claude"]["status"] == "not_started"
    assert "Result: unresolved\n" in out
    w.assert_checkout_untouched()


def test_harmony_leak_ends_the_attempt_and_hands_off(make_world):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1},
                   c={"edits": {"calc.py": FIXED}})
    w.provider.chat_body = load("provider/harmony_leak_response.json")
    code, out, err = w.run(w.argv())
    assert code == 0, (out, err)
    assert len(w.provider.chat_requests) == 1
    rec = w.record()
    assert rec["darkbloom"]["status"] == "tool_leak" and rec["handoff_reason"] == "tool_leak"
    assert rec["winner"] == "claude"
    assert HANDOFF + "tool-call markup detected.\n" in err
    assert len(w.control.by_arm("c")) == 1
    assert w.control.finishes[0]["statuses"] == [529], "the leak must not reach the agent"


def test_budget_too_small_for_one_darkbloom_request_stops_with_exit_4(make_world):
    w = make_world(d={"requests": 1}, c={"edits": {"calc.py": FIXED}})
    # ruling 61: the fake agent's request (max_tokens 1000, a tiny body) reserves about 360
    # microdollars, so the budget must sit below that to be too small for one request
    code, out, err = w.run(w.argv("--budget", "0.0003"))
    assert code == 4, (out, err)
    assert w.provider.chat_requests == []
    assert w.control.by_arm("c") == []
    rec = w.record()
    assert rec["result"] == "budget_exhausted" and rec["error"] == "budget_exhausted"
    assert rec["winner"] is None
    assert HANDOFF not in err
    w.assert_checkout_untouched()


def test_keys_appear_nowhere(make_world):
    w = make_world(d={"edits": {"calc.py": STILL_WRONG}, "requests": 2},
                   c={"edits": {"calc.py": FIXED}})
    code, out, err = w.run(w.argv("--apply"))
    assert code == 0, (out, err)
    assert w.control.scanned > 0, "no workspace file was scanned"
    assert w.control.leaks == [], w.control.leaks
    texts = {"stdout": out.encode(), "stderr": err.encode()}
    for base in (w.home, w.repo):
        for dirpath, _dirs, files in os.walk(str(base)):
            for name in files:
                p = Path(dirpath) / name
                if not p.is_symlink():
                    texts[str(p)] = p.read_bytes()
    assert any(k.endswith("run.json") for k in texts) and any(k.endswith("change.patch") for k in texts)
    for where, data in texts.items():
        for key in (D_KEY, C_KEY):
            assert key.encode() not in data, "%s holds a key" % where
    # What each side was handed: the keys go only where they belong.
    d_env = w.control.by_arm("d")[0]["env"]
    c_env = w.control.by_arm("c")[0]["env"]
    assert all(D_KEY not in v and C_KEY not in v for v in d_env.values())
    # Claude gets a local relay and its client key; the real Anthropic key stays in the relay.
    assert all(D_KEY not in v and C_KEY not in v for v in c_env.values())
    assert c_env["ANTHROPIC_API_KEY"] != C_KEY
    assert c_env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
    assert w.provider.chat_requests
    for headers, body in w.provider.chat_requests:
        assert headers.get("Authorization") == "Bearer " + D_KEY
        assert C_KEY not in json.dumps(body)


def test_bridge_calls_reach_the_record(make_world):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 2})
    code, out, err = w.run(w.argv())
    assert code == 0, (out, err)
    assert len(w.provider.chat_requests) == 2
    rows = w.record()["darkbloom"]["calls"]
    assert len(rows) == 2, rows
    # 300 prompt tokens at 0.00000007 plus 50 completion tokens at 0.00000035, rounded up once.
    assert [r["known_microusd"] for r in rows] == [39, 39]
    assert [r["unknown_microusd"] for r in rows] == [0, 0]
    assert [r["input_tokens"] for r in rows] == [300, 300]
    assert [r["output_tokens"] for r in rows] == [50, 50]
    assert [r["request"] for r in rows] == [1, 2]
    rec = w.record()
    assert rec["darkbloom"]["known_microusd"] == 78
    assert rec["darkbloom"]["input_tokens"] == 600 and rec["darkbloom"]["output_tokens"] == 100


def test_end_to_end_run_prices_from_the_scripted_endpoint(make_world):
    w = make_world(d={"edits": {"calc.py": FIXED}, "requests": 1})
    code, out, err = w.run(w.argv())
    assert code == 0, (out, err)
    assert w.provider.model_requests == 1
    price = w.record()["price"]
    assert price["model"] == "qwen4-35b-a3b"
    assert price["input_usd_per_token"] == "7E-8" or float(price["input_usd_per_token"]) == 7e-8
