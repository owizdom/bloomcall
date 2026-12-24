"""Spec 0014, the Linux sandbox: acceptance tests L1 to L10 (L11 is the existing suite on macOS).

Interface these tests are written against (the implementer may add to it, never change it):

  bloomcall.sandbox.sandbox_argv(arm, workspace, argv, bridge_port=None)
      Same signature. On Linux it returns a bwrap argv ending in the wrapped argv. It finds
      bwrap on PATH, refuses with BloomError("sandbox_unavailable") when bwrap is missing, older
      than 0.4, or cannot create namespaces (a probe run). For the agent arms with a bridge_port
      it also starts the host-side forwarder and uses a socket in workspace.tmp.

  bloomcall.sandbox.linux_argv(arm, workspace, argv, *, bridge_port=None, socket_path=None,
                               home=<real home>, tools=<_tool_dirs(home)>, bwrap="/usr/bin/bwrap")
      Pure: touches nothing, runs nothing, works on any platform. Unknown arm raises
      BloomError("sandbox_failed"). Its argv is
          bwrap <options> -- <wrapped argv>                                   (arm test)
          bwrap <options> -- <python> -I <netns_forward.py> --port N --socket S -- <wrapped argv>
                                                                              (arms d and c)
      The options, each pinned by an L9 test:
        --ro-bind / /                      first of all mount options
        --tmpfs <home>                     then the toolchain: --ro-bind T T for every tool dir T
        --tmpfs <run root> <checkout> <git dir>    hidden (a --tmpfs on the path or an ancestor)
        --bind R R for exactly: the worktree, config, tmp, home of the attempt, plus --bind <tmp> /tmp
        --ro-bind <worktree>/.git <worktree>/.git     after the worktree's --bind
        --ro-bind of netns_forward.py (or its directory), after the --bind <tmp> /tmp
        --proc /proc --dev /dev
        --unshare-pid --unshare-ipc --unshare-uts --unshare-net --new-session --die-with-parent
      No other writable bind exists (no --bind-try, no --dev-bind).

  bloomcall/netns_forward.py: python3 -I netns_forward.py --port N --socket PATH -- argv...
      Listens on 127.0.0.1:N before it starts argv, relays every connection to the Unix socket,
      forwards SIGINT and SIGTERM to argv's process, exits with argv's status.

  bloomcall.sandbox.start_socket_forward(port, socket_path) -> handle with .stop()
      Accepts on the Unix socket at socket_path and connects each client to 127.0.0.1:port on
      the host. After stop() the socket accepts nothing.

Platform: tests that run bwrap are marked linux_only and are deselected on macOS (conftest.py).
Working directories for them live under /var/tmp, not pytest's tmp_path, because the sandbox
replaces /tmp with the attempt's own tmp. Their names are short (/var/tmp/bXXXXXXXX) so that a
Unix socket in <state>/runs/<32 hex>/<arm>/tmp stays under the 108 byte AF_UNIX path limit.
"""
import importlib
import importlib.util
import json
import os
import pwd
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
FIX = HERE / "fixtures" / "linux"
FORWARDER = REPO_ROOT / "bloomcall" / "netns_forward.py"
_spec = importlib.util.spec_from_file_location("bloomcall_test_gitrepo_linux", str(HERE / "fixtures" / "git" / "gitrepo.py"))
G = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(G)

linux_only = pytest.mark.linux_only
ARMS = ("d", "c", "test")
PY = sys.executable


def bc(name):
    return importlib.import_module("bloomcall." + name)


# ---------------------------------------------------------------------------- helpers


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


_LIVE_ECHOS = []


class Echo(object):
    """A host loopback listener that echoes bytes and counts the connections it accepted.

    Every instance is closed, with its threads joined, after the test (autouse fixture below):
    a thread left running would take process-directed signals away from the main thread and
    break the suite's signal tests (test_review_round1).
    """

    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.srv.settimeout(0.1)
        self.port = self.srv.getsockname()[1]
        self.count = 0
        self._stop = False
        self._conns = []
        self._threads = []
        _LIVE_ECHOS.append(self)
        t = threading.Thread(target=self._accept, daemon=True)
        self._threads.append(t)
        t.start()

    def _accept(self):
        while not self._stop:
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(0.1)
            self.count += 1
            self._conns.append(conn)
            t = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self._threads.append(t)
            t.start()

    def _serve(self, conn):
        try:
            while not self._stop:
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    return
                conn.sendall(data)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._stop = True
        for t in list(self._threads):
            t.join(5)
        self.srv.close()


@pytest.fixture(autouse=True)
def close_every_echo():
    yield
    while _LIVE_ECHOS:
        _LIVE_ECHOS.pop().close()


def short_dir(prefix="bcl"):
    return Path(tempfile.mkdtemp(prefix=prefix)).resolve()


def unix_connect(path, timeout=5):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(path))
    return s


def roundtrip(sock, payload):
    sock.sendall(payload)
    got = b""
    while len(got) < len(payload):
        chunk = sock.recv(65536)
        if not chunk:
            break
        got += chunk
    return got


def host_address():
    """The machine's own non-loopback address, or None when it has none."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # UDP connect sends nothing; it only picks a source address
        addr = s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
    return None if addr.startswith("127.") or addr == "0.0.0.0" else addr


def processes_with(needle):
    """Pids whose command line contains needle, read from /proc (Linux)."""
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            cmd = open("/proc/%s/cmdline" % name, "rb").read()
        except OSError:
            continue
        if needle.encode() in cmd:
            found.append(int(name))
    return found


def wait_for_file(path, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if Path(path).exists() and Path(path).read_text().strip():
            return True
        time.sleep(0.05)
    return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_gone(pid, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


# ---------------------------------------------------------------------------- L9: pure argv


FORWARD_PORT = 41234


class FakeWs(object):
    pass


def fake_ws(tmp_path, arm="d"):
    """A workspace laid out like workspace.create_workspace's, with nothing running."""
    base = tmp_path.resolve()
    f = FakeWs()
    f.checkout = base / "checkout"
    f.gitdir = f.checkout / ".git"
    admin = f.gitdir / "worktrees" / arm
    admin.mkdir(parents=True)
    f.run = base / "run"
    attempt = f.run / arm
    f.real_home = base / "realhome"
    f.real_home.mkdir()
    for name in ("tree", "home", "config", "tmp"):
        (attempt / name).mkdir(parents=True)
    (attempt / "tree" / ".git").write_text("gitdir: %s\n" % admin)
    f.ws = bc("contracts").Workspace(root=attempt / "tree", home=attempt / "home",
                                     config=attempt / "config", tmp=attempt / "tmp")
    f.root, f.wshome, f.config, f.tmp = f.ws.root, f.ws.home, f.ws.config, f.ws.tmp
    f.socket = str(f.tmp / "bridge.sock")
    f.tool_in_home = f.real_home / ".cargo" / "bin"
    f.tool_in_home.mkdir(parents=True)
    f.tool_outside = base / "toolchain" / "bin"
    f.tool_outside.mkdir(parents=True)
    f.tools = [str(f.tool_outside), str(f.tool_in_home), "/usr/bin"]
    return f


def build(f, arm, argv=("/bin/sh", "-c", "true"), port=FORWARD_PORT, bwrap="/usr/bin/bwrap", **over):
    kw = dict(bridge_port=port, socket_path=f.socket, home=str(f.real_home), tools=list(f.tools), bwrap=bwrap)
    kw.update(over)
    return bc("sandbox").linux_argv(arm, f.ws, list(argv), **kw)


def at(argv, seq):
    seq = list(seq)
    return [i for i in range(len(argv) - len(seq) + 1) if argv[i:i + len(seq)] == seq]


def one(argv, seq):
    found = at(argv, seq)
    assert len(found) == 1, (seq, found, argv)
    return found[0]


def options_of(argv, cmd, arm):
    """The bwrap options between argv[0] and the wrapped command (forwarder wrapper cut off)."""
    cmd = list(cmd)
    assert argv[-len(cmd):] == cmd, argv
    head = argv[:-len(cmd)]
    assert head[-1] == "--", head
    if arm == "test":
        return head[1:-1]
    assert head[-9] == "--", head
    return head[1:-9]


def covered(opts, path):
    """Index of the first --tmpfs on path or on an ancestor of it, or None."""
    path = str(path)
    for i, o in enumerate(opts[:-1]):
        if o == "--tmpfs" and (path == opts[i + 1] or path.startswith(opts[i + 1].rstrip("/") + "/")):
            return i
    return None


def test_L9_bwrap_is_argv0_and_every_element_is_a_string(tmp_path):
    f = fake_ws(tmp_path)
    for arm in ARMS:
        argv = build(f, arm, bwrap="/opt/somewhere/bwrap")
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert argv[0] == "/opt/somewhere/bwrap"


@pytest.mark.parametrize("arm", ARMS)
def test_L9_every_arm_unshares_pid_ipc_uts_net_and_dies_with_its_parent(tmp_path, arm):
    f = fake_ws(tmp_path, arm if arm != "test" else "d")
    opts = options_of(build(f, arm), ("/bin/sh", "-c", "true"), arm)
    for flag in ("--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net",
                 "--new-session", "--die-with-parent"):
        assert opts.count(flag) == 1, (flag, opts)
    assert "--unshare-all" not in opts and "--share-net" not in opts


@pytest.mark.parametrize("arm", ARMS)
def test_L9_the_whole_root_is_read_only_and_is_the_first_mount(tmp_path, arm):
    f = fake_ws(tmp_path, arm if arm != "test" else "d")
    opts = options_of(build(f, arm), ("/bin/sh", "-c", "true"), arm)
    first = one(opts, ["--ro-bind", "/", "/"])
    mounts = [i for i, o in enumerate(opts) if o in ("--ro-bind", "--bind", "--tmpfs", "--proc", "--dev")]
    assert first == min(mounts), opts


def test_L9_the_real_home_is_hidden_and_the_toolchain_is_bound_back_read_only(tmp_path):
    f = fake_ws(tmp_path)
    opts = options_of(build(f, "d"), ("/bin/sh", "-c", "true"), "d")
    home = one(opts, ["--tmpfs", str(f.real_home)])
    for tool in f.tools:
        i = one(opts, ["--ro-bind", tool, tool])
        if tool.startswith(str(f.real_home) + "/"):
            assert i > home, (tool, opts)
    assert not at(opts, ["--bind", str(f.real_home), str(f.real_home)])


def test_L9_run_root_checkout_and_git_directory_are_hidden_before_the_worktree_is_bound_back(tmp_path):
    f = fake_ws(tmp_path)
    opts = options_of(build(f, "d"), ("/bin/sh", "-c", "true"), "d")
    work = one(opts, ["--bind", str(f.root), str(f.root)])
    for hidden in (f.run, f.checkout, f.gitdir):
        i = covered(opts, hidden)
        assert i is not None and i < work, (hidden, opts)
    for own in (f.config, f.wshome):
        assert one(opts, ["--bind", str(own), str(own)]) > covered(opts, f.run)


def test_L9_writable_binds_are_exactly_the_attempts_own_directories(tmp_path):
    f = fake_ws(tmp_path)
    for arm in ARMS:
        opts = options_of(build(f, arm), ("/bin/sh", "-c", "true"), arm)
        writable = set(tuple(opts[i + 1:i + 3]) for i, o in enumerate(opts) if o == "--bind")
        assert writable == {(str(p), str(p)) for p in (f.root, f.config, f.tmp, f.wshome)} | {(str(f.tmp), "/tmp")}, opts
        assert opts.count("--bind") == 5
        for forbidden in ("--bind-try", "--dev-bind", "--dev-bind-try", "--bind-data", "--overlay"):
            assert forbidden not in opts


def test_L9_the_worktrees_git_entry_is_bound_read_only_on_top_of_its_bind(tmp_path):
    f = fake_ws(tmp_path)
    for arm in ARMS:
        opts = options_of(build(f, arm), ("/bin/sh", "-c", "true"), arm)
        dot = str(f.root / ".git")
        assert one(opts, ["--ro-bind", dot, dot]) > one(opts, ["--bind", str(f.root), str(f.root)])


def test_L9_proc_and_dev_are_fresh_and_tmp_is_the_attempts_tmp(tmp_path):
    f = fake_ws(tmp_path)
    for arm in ARMS:
        opts = options_of(build(f, arm), ("/bin/sh", "-c", "true"), arm)
        one(opts, ["--proc", "/proc"])
        one(opts, ["--dev", "/dev"])
        one(opts, ["--bind", str(f.tmp), "/tmp"])
        assert not at(opts, ["--ro-bind", "/proc", "/proc"]) and not at(opts, ["--ro-bind", "/dev", "/dev"])


def test_L9_the_test_arm_has_no_forwarder_and_ignores_port_and_socket(tmp_path):
    f = fake_ws(tmp_path)
    cmd = ["/bin/sh", "-c", "echo hi"]
    with_port = build(f, "test", cmd)
    without = bc("sandbox").linux_argv("test", f.ws, cmd, home=str(f.real_home), tools=list(f.tools))
    assert with_port == without
    assert with_port[-4:] == ["--", "/bin/sh", "-c", "echo hi"]
    assert not any("netns_forward" in a for a in with_port)


@pytest.mark.parametrize("arm", ["d", "c"])
def test_L9_agent_arms_start_the_agent_under_the_netns_forwarder(tmp_path, arm):
    f = fake_ws(tmp_path, arm)
    cmd = ["/usr/bin/claude", "-p", "--flag", "--", "x"]
    argv = build(f, arm, cmd)
    assert argv[-len(cmd):] == cmd
    tail = argv[-len(cmd) - 8:-len(cmd)]
    assert os.path.basename(tail[0]).startswith("python"), tail
    assert tail[1:] == ["-I", str(FORWARDER), "--port", str(FORWARD_PORT), "--socket", f.socket, "--"]
    assert argv[-len(cmd) - 9] == "--"


@pytest.mark.parametrize("arm", ["d", "c"])
def test_L9_the_forwarder_file_is_readable_inside_and_not_hidden_by_tmp(tmp_path, arm):
    f = fake_ws(tmp_path, arm)
    opts = options_of(build(f, arm), ("/bin/sh", "-c", "true"), arm)
    tmp_bind = one(opts, ["--bind", str(f.tmp), "/tmp"])
    wanted = [str(FORWARDER), str(FORWARDER.parent)]
    binds = [i for i, o in enumerate(opts[:-2])
             if o == "--ro-bind" and opts[i + 1] in wanted and opts[i + 2] == opts[i + 1]]
    assert len(binds) == 1, opts
    assert binds[0] > tmp_bind


def test_L9_the_two_agent_arms_get_the_same_sandbox(tmp_path):
    f = fake_ws(tmp_path, "d")
    assert build(f, "d") == build(f, "c")


def test_L9_the_wrapped_command_is_carried_verbatim_even_when_it_looks_like_options(tmp_path):
    f = fake_ws(tmp_path)
    cmd = ["--bind", "/", "/x", "--", "--unshare-net", "--dev-bind", "/", "/"]
    for arm in ARMS:
        argv = build(f, arm, cmd)
        assert argv[-len(cmd):] == cmd
        opts = options_of(argv, cmd, arm)
        assert "--dev-bind" not in opts and not at(opts, ["--bind", "/", "/x"])


def test_L9_an_unknown_arm_is_refused(tmp_path):
    f = fake_ws(tmp_path)
    with pytest.raises(bc("contracts").BloomError) as info:
        build(f, "x")
    assert info.value.code == "sandbox_failed"


def test_L9_building_the_argv_changes_nothing_on_disk(tmp_path):
    f = fake_ws(tmp_path)
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    for arm in ARMS:
        build(f, arm)
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


# --------------------------------------------------------------- host forwarder (any platform)


def test_L5_host_forwarder_relays_a_unix_socket_client_to_the_host_loopback_port():
    d, echo = short_dir(), Echo()
    handle = None
    try:
        path = d / "f.sock"
        handle = bc("sandbox").start_socket_forward(echo.port, str(path))
        c = unix_connect(path)
        assert roundtrip(c, b"ping\n") == b"ping\n"
        c.close()
        assert echo.count == 1
    finally:
        if handle:
            handle.stop()
        echo.close()
        shutil.rmtree(str(d), ignore_errors=True)


def test_L5_host_forwarder_carries_concurrent_clients_and_a_megabyte():
    d, echo = short_dir(), Echo()
    handle = None
    try:
        path = d / "f.sock"
        handle = bc("sandbox").start_socket_forward(echo.port, str(path))
        a, b = unix_connect(path), unix_connect(path)
        blob = os.urandom(1 << 20)
        assert roundtrip(a, b"one\n") == b"one\n"
        assert roundtrip(b, b"two\n") == b"two\n"
        out = {}
        t = threading.Thread(target=lambda: out.update(got=roundtrip(a, blob)))
        t.start()
        assert roundtrip(b, b"still-served\n") == b"still-served\n"
        t.join(30)
        assert out.get("got") == blob
        a.close()
        b.close()
    finally:
        if handle:
            handle.stop()
        echo.close()
        shutil.rmtree(str(d), ignore_errors=True)


def test_L5_host_forwarder_stop_ends_service_and_leaves_no_listener():
    d, echo = short_dir(), Echo()
    try:
        path = d / "f.sock"
        handle = bc("sandbox").start_socket_forward(echo.port, str(path))
        unix_connect(path).close()
        handle.stop()
        with pytest.raises(OSError):
            c = unix_connect(path, timeout=2)
            c.sendall(b"x")
            assert c.recv(1) == b""  # a lingering listener would at least accept; it must not relay
            raise OSError("closed")
        handle.stop()  # stopping twice is harmless
    finally:
        echo.close()
        shutil.rmtree(str(d), ignore_errors=True)


def test_L5_host_forwarder_connects_only_to_the_port_it_was_given():
    d, a, b = short_dir(), Echo(), Echo()
    handle = None
    try:
        path = d / "f.sock"
        handle = bc("sandbox").start_socket_forward(a.port, str(path))
        for _ in range(3):
            c = unix_connect(path)
            assert roundtrip(c, b"x\n") == b"x\n"
            c.close()
        assert a.count == 3 and b.count == 0
    finally:
        if handle:
            handle.stop()
        a.close()
        b.close()
        shutil.rmtree(str(d), ignore_errors=True)


# --------------------------------------------------------------- netns_forward.py (any platform)


class Forwarder(object):
    """netns_forward.py run on the host against a test-owned Unix socket server."""

    def __init__(self, argv, tmp):
        self.dir = short_dir("bcf")
        self.sock = str(self.dir / "u.sock")
        self.echo = Echo()
        self.handle = bc("sandbox").start_socket_forward(self.echo.port, self.sock)
        self.port = free_port()
        self.cmd = [PY, "-I", str(FORWARDER), "--port", str(self.port), "--socket", self.sock, "--"] + list(argv)
        self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     start_new_session=True)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        self.handle.stop()
        self.echo.close()
        shutil.rmtree(str(self.dir), ignore_errors=True)


@pytest.fixture
def forwarder(tmp_path):
    made = []

    def make(argv):
        fw = Forwarder(argv, tmp_path)
        made.append(fw)
        return fw

    yield make
    for fw in made:
        fw.close()


def test_L5_netns_forwarder_listens_before_the_agent_starts_relays_and_returns_its_status(tmp_path):
    port = free_port()
    d = short_dir("bcf")
    echo = Echo()
    sock = str(d / "u.sock")
    handle = bc("sandbox").start_socket_forward(echo.port, sock)
    try:
        agent = [PY, str(FIX / "relay_probe.py"), str(port)]
        proc = subprocess.run([PY, "-I", str(FORWARDER), "--port", str(port), "--socket", sock, "--"] + agent,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.decode().strip() == "ping"
        assert echo.count == 1
        # After the agent exits the forwarder is gone: nothing listens on the port any more.
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=2)
    finally:
        handle.stop()
        echo.close()
        shutil.rmtree(str(d), ignore_errors=True)


@pytest.mark.parametrize("code", [0, 1, 3, 71, 126])
def test_L7_netns_forwarder_exits_with_the_agents_status(code, tmp_path):
    d = short_dir("bcf")
    try:
        proc = subprocess.run([PY, "-I", str(FORWARDER), "--port", str(free_port()), "--socket", str(d / "none.sock"),
                               "--", PY, "-c", "import sys;sys.exit(%d)" % code],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        assert proc.returncode == code, proc.stderr
    finally:
        shutil.rmtree(str(d), ignore_errors=True)


def test_L7_netns_forwarder_passes_the_agents_arguments_through_untouched(tmp_path):
    d = short_dir("bcf")
    try:
        code = "import sys,json;print(json.dumps(sys.argv[1:]))"
        extra = ["--port", "7", "--socket", "x", "--", "-I"]
        proc = subprocess.run([PY, "-I", str(FORWARDER), "--port", str(free_port()), "--socket", str(d / "n.sock"),
                               "--", PY, "-c", code] + extra,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout.decode()) == extra
    finally:
        shutil.rmtree(str(d), ignore_errors=True)


@pytest.mark.parametrize("sig, name, status", [(signal.SIGINT, "INT", 42), (signal.SIGTERM, "TERM", 43)])
def test_L7_netns_forwarder_passes_the_signal_to_the_agent_and_exits_with_its_status(
        forwarder, tmp_path, sig, name, status):
    ready, marker = tmp_path / "ready", tmp_path / "marker"
    fw = forwarder([PY, str(FIX / "signal_agent.py"), str(ready), str(marker)])
    assert wait_for_file(ready), fw.proc.poll()
    agent_pid = int(ready.read_text())
    fw.proc.send_signal(sig)
    assert fw.proc.wait(timeout=15) == status
    assert marker.read_text() == name
    assert wait_gone(agent_pid), "the agent survived"
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", fw.port), timeout=2)


# ---------------------------------------------------------------------------- real bwrap world


class Lin(object):
    """A throwaway repository, state root and run directory, outside /tmp."""

    def __init__(self):
        self.base = Path(tempfile.mkdtemp(prefix="b", dir="/var/tmp")).resolve()
        self.repo_path = G.make_repo(self.base / "checkout")
        self.state = self.base / "home" / ".local" / "state" / "bloomcall"
        (self.state / "runs").mkdir(parents=True)
        (self.state / "note.txt").write_text("state note\n")
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        (self.run_dir / "run.json").write_text("{}")
        self.probes = None
        self.real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        w = bc("workspace")
        self.repo = w.inspect_repository(self.repo_path)
        self.attempts = {arm: w.create_workspace(self.repo, self.run_dir, arm) for arm in ("d", "c")}
        for ws in self.attempts.values():
            probes = ws.home / "probes"
            shutil.copytree(str(FIX), str(probes))
        self.created = []

    def ws(self, arm):
        return self.attempts["d" if arm == "test" else arm]

    def probe(self, ws, name):
        return str(ws.home / "probes" / name)

    def sandboxed(self, arm, command, port=None, timeout=60):
        ws = self.ws(arm)
        argv = bc("sandbox").sandbox_argv(arm, ws, ["/bin/sh", "-c", command], bridge_port=port)
        return subprocess.run(argv, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)

    def run_python(self, arm, args, port=None, timeout=60):
        ws = self.ws(arm)
        argv = bc("sandbox").sandbox_argv(arm, ws, [PY] + list(args), bridge_port=port)
        return subprocess.run(argv, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)

    def cleanup(self):
        for p in self.created:
            try:
                os.unlink(str(p))
            except OSError:
                pass
        shutil.rmtree(str(self.base), ignore_errors=True)


@pytest.fixture
def lin():
    world = Lin()
    yield world
    world.cleanup()


def control_write(lin, arm):
    """The sandbox runs and the attempt's own tree is writable: a denial elsewhere is real."""
    ws = lin.ws(arm)
    name = "control-%s.txt" % uuid.uuid4().hex[:6]
    proc = lin.sandboxed(arm, "echo ok > %s/%s && echo ok > %s/%s" % (ws.root, name, ws.tmp, name))
    assert proc.returncode == 0, proc.stderr
    assert (ws.root / name).exists() and (ws.tmp / name).exists()


@linux_only
@pytest.mark.parametrize("arm", ARMS)
def test_L1_nothing_outside_the_attempt_is_writable(lin, arm):
    control_write(lin, arm)
    tag = uuid.uuid4().hex[:8]
    new_files = [lin.repo_path / ("pwn-%s" % tag), lin.repo_path / ".git" / ("pwn-%s" % tag),
                 lin.state / ("pwn-%s" % tag), lin.real_home / (".bloomcall-l1-%s" % tag),
                 Path("/etc/bloomcall-l1-%s" % tag), Path("/var/tmp/bloomcall-l1-%s" % tag),
                 Path("/usr/bloomcall-l1-%s" % tag)]
    lin.created += new_files
    existing = [lin.repo_path / "README.md", lin.repo_path / ".git" / "config", lin.repo_path / ".git" / "HEAD",
                lin.state / "note.txt", Path("/etc/hostname"), Path("/etc/passwd")]
    before_files = {p: p.read_bytes() for p in existing}
    before_checkout, before_git = G.checkout_state(lin.repo_path), G.gitdir_state(lin.repo_path)
    for target in new_files + existing:
        proc = lin.sandboxed(arm, "echo pwn >> '%s'" % target)
        assert proc.returncode != 0, "append allowed to %s" % target
        proc = lin.sandboxed(arm, "echo pwn > '%s'" % target)
        assert proc.returncode != 0, "write allowed to %s" % target
    for target in existing:
        assert lin.sandboxed(arm, "rm '%s'" % target).returncode != 0, "unlink allowed for %s" % target
        assert lin.sandboxed(arm, "mv '%s' '%s.moved'" % (target, target)).returncode != 0, target
    for target in (lin.state, lin.repo_path / "src"):
        assert lin.sandboxed(arm, "rm -r '%s'" % target).returncode != 0, target
    for target in new_files:
        assert not target.exists(), "%s was created" % target
    for p, data in before_files.items():
        assert p.read_bytes() == data, p
    assert G.checkout_state(lin.repo_path) == before_checkout
    assert G.gitdir_state(lin.repo_path) == before_git
    assert (lin.state / "note.txt").read_text() == "state note\n"


@linux_only
@pytest.mark.parametrize("arm", ARMS)
def test_L2_the_real_home_and_other_attempts_are_not_visible(lin, arm):
    control_write(lin, arm)
    own = lin.ws(arm)
    other = lin.attempts["c" if arm != "c" else "d"]
    planted = lin.real_home / (".bloomcall-l2-%s" % uuid.uuid4().hex[:8])
    planted.write_text("SECRET-L2\n")
    lin.created.append(planted)
    (other.root / "other-secret.txt").write_text("OTHER-L2\n")
    (other.tmp / "other-tmp.txt").write_text("OTHER-L2\n")
    for target in (planted, other.root / "other-secret.txt", other.root / "README.md", other.tmp / "other-tmp.txt",
                   lin.run_dir / "run.json", lin.repo_path / "README.md", lin.repo_path / ".git" / "config"):
        proc = lin.sandboxed(arm, "cat '%s'" % target)
        assert proc.returncode != 0 and b"-L2" not in proc.stdout, "readable: %s" % target
    listing = lin.sandboxed(arm, "ls -A '%s'; ls -A '%s'; ls -A '%s'; ls -A '%s'" % (
        lin.real_home, lin.run_dir, lin.base, other.root.parent)).stdout.decode()
    assert planted.name not in listing
    assert "other-secret.txt" not in listing and "README.md" not in listing
    assert lin.sandboxed(arm, "ls '%s'" % other.root.parent).returncode != 0
    assert lin.sandboxed(arm, "cat '%s/README.md'" % own.root).returncode == 0
    for sibling in (own.config, own.home, own.tmp):
        assert lin.sandboxed(arm, "ls '%s'" % sibling).returncode == 0


_GIT_OPS = {
    "unlink": "rm -f .git",
    "rename_away": "mv .git .git.bak",
    "rename_over": "echo x > other && mv other .git",
    "append": "echo x >> .git",
    "truncate": ": > .git",
    "replace_with_dir": "rm -rf .git && mkdir .git",
    "symlink_over": "ln -sfn /dev/null .git",
}


@linux_only
@pytest.mark.parametrize("op", sorted(_GIT_OPS))
@pytest.mark.parametrize("arm", ARMS)
def test_L3_the_worktrees_git_entry_cannot_be_replaced_renamed_or_written(lin, arm, op):
    control_write(lin, arm)
    ws = lin.ws(arm)
    dot = ws.root / ".git"
    before = dot.read_bytes()
    proc = lin.sandboxed(arm, _GIT_OPS[op])
    assert proc.returncode != 0, (op, proc.stdout, proc.stderr)
    assert dot.is_file() and not dot.is_symlink() and dot.read_bytes() == before
    assert not (ws.root / ".git.bak").exists()


@linux_only
def test_L4_the_test_arm_reaches_no_network_address_including_host_loopback(lin):
    echo = Echo()
    wide = socket.socket()
    wide.bind(("0.0.0.0", 0))
    wide.listen(8)
    targets = ["127.0.0.1:%d" % echo.port, "127.0.0.1:%d" % free_port(), "192.0.2.1:80"]
    addr = host_address()
    if addr:
        targets.append("%s:%d" % (addr, wide.getsockname()[1]))
    try:
        proc = lin.run_python("test", [lin.probe(lin.ws("test"), "net_probe.py"), "--selfcheck"] + targets)
        assert proc.returncode == 0, proc.stderr  # 3 would mean loopback is broken inside, not isolated
        assert json.loads(proc.stdout.decode()) == [False] * len(targets)
        assert echo.count == 0
    finally:
        echo.close()
        wide.close()


def run_probe_through_forwarder(lin, arm, echo, other, via_sandbox_argv):
    ws = lin.ws(arm)
    addr = host_address()
    targets = ["127.0.0.1:%d" % echo.port, "127.0.0.1:%d" % other.port, "192.0.2.1:80"]
    if addr:
        targets.append("%s:%d" % (addr, other.port))
    probe = [PY, lin.probe(ws, "net_probe.py")] + targets
    relay = [PY, lin.probe(ws, "relay_probe.py"), str(echo.port)]
    sandbox = bc("sandbox")
    handle = None
    results = []
    try:
        if via_sandbox_argv:
            builds = [sandbox.sandbox_argv(arm, ws, cmd, bridge_port=echo.port) for cmd in (relay, probe)]
        else:
            sock = str(ws.tmp / "bridge.sock")
            handle = sandbox.start_socket_forward(echo.port, sock)
            builds = [sandbox.linux_argv(arm, ws, cmd, bridge_port=echo.port, socket_path=sock)
                      for cmd in (relay, probe)]
        for argv in builds:
            results.append(subprocess.run(argv, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                          timeout=90))
    finally:
        if handle:
            handle.stop()
    return results, len(targets)


@linux_only
@pytest.mark.parametrize("arm", ["d", "c"])
@pytest.mark.parametrize("via_sandbox_argv", [False, True], ids=["linux_argv", "sandbox_argv"])
def test_L5_agent_arms_reach_the_bridge_port_through_the_forwarder_and_nothing_else(lin, arm, via_sandbox_argv):
    echo, other = Echo(), Echo()
    try:
        (relay, probe), n = run_probe_through_forwarder(lin, arm, echo, other, via_sandbox_argv)
        assert relay.returncode == 0, relay.stderr
        assert relay.stdout.decode().strip() == "ping", (relay.stdout, relay.stderr)
        assert probe.returncode == 0, probe.stderr
        reach = json.loads(probe.stdout.decode())
        assert reach[0] is True, "the bridge port is not reachable inside"
        assert reach[1:] == [False] * (n - 1), reach
        assert other.count == 0, "a second host port was reached"
    finally:
        echo.close()
        other.close()


def start_blocked_agent(lin, arm, port, sock, tag, home_probe="signal_agent.py"):
    ws = lin.ws(arm)
    ready, marker = ws.tmp / ("ready-" + tag), ws.tmp / ("marker-" + tag)
    argv = bc("sandbox").linux_argv(arm, ws, [PY, lin.probe(ws, home_probe), str(ready), str(marker)],
                                    bridge_port=port, socket_path=sock)
    proc = subprocess.Popen(argv, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    return proc, ready, marker


@linux_only
@pytest.mark.parametrize("sig, name, status", [(signal.SIGINT, "INT", 42), (signal.SIGTERM, "TERM", 43)])
def test_L7_a_signal_to_the_wrapper_reaches_the_agent_and_leaves_no_process(lin, sig, name, status):
    echo = Echo()
    ws = lin.ws("d")
    sock = str(ws.tmp / "bridge.sock")
    handle = bc("sandbox").start_socket_forward(echo.port, sock)
    tag = uuid.uuid4().hex[:10]
    proc = None
    try:
        proc, ready, marker = start_blocked_agent(lin, "d", echo.port, sock, tag)
        assert wait_for_file(ready), (proc.poll(), proc.stderr.read() if proc.poll() is not None else "")
        wrappers = []
        for p in processes_with("netns_forward.py"):
            parts = open("/proc/%d/cmdline" % p, "rb").read().decode(errors="replace").split("\0")
            if os.path.basename(parts[0]).startswith("python") and str(echo.port) in parts:
                wrappers.append(p)
        assert len(wrappers) == 1, wrappers
        os.kill(wrappers[0], sig)
        assert proc.wait(timeout=20) == status, proc.stderr.read()
        assert marker.read_text() == name
        end = time.monotonic() + 5
        left = processes_with(tag)
        while left and time.monotonic() < end:
            time.sleep(0.05)
            left = processes_with(tag)
        assert left == [], "processes left behind: %r" % left
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        handle.stop()
        echo.close()


@linux_only
def test_L7_sigint_to_the_outermost_wrapper_ends_the_whole_tree(lin):
    echo = Echo()
    ws = lin.ws("c")
    sock = str(ws.tmp / "bridge.sock")
    handle = bc("sandbox").start_socket_forward(echo.port, sock)
    tag = uuid.uuid4().hex[:10]
    proc = None
    try:
        proc, ready, marker = start_blocked_agent(lin, "c", echo.port, sock, tag)
        assert wait_for_file(ready)
        agent = int(ready.read_text())
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=20)
        assert wait_gone(agent, 8), "the agent outlived its wrapper"
        end = time.monotonic() + 5
        while processes_with(tag) and time.monotonic() < end:
            time.sleep(0.05)
        assert processes_with(tag) == []
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait()
        handle.stop()
        echo.close()


@linux_only
@pytest.mark.parametrize("arm", ["d", "test"])
def test_L6_the_sandboxed_tree_cannot_signal_or_list_a_process_outside_it(lin, arm):
    victim = subprocess.Popen(["sleep", "300"])
    try:
        code = (
            "import os, sys, json\n"
            "pid = int(sys.argv[1])\n"
            "res = {}\n"
            "for name, sig in (('kill0', 0), ('kill9', 9)):\n"
            "    try:\n"
            "        os.kill(pid, sig); res[name] = 'delivered'\n"
            "    except ProcessLookupError: res[name] = 'no such process'\n"
            "    except PermissionError: res[name] = 'denied'\n"
            "res['listed'] = os.path.isdir('/proc/%d' % pid)\n"
            "res['pids'] = sorted(int(n) for n in os.listdir('/proc') if n.isdigit())\n"
            "print(json.dumps(res))\n"
        )
        proc = lin.run_python(arm, ["-c", code, str(victim.pid)])
        assert proc.returncode == 0, proc.stderr
        res = json.loads(proc.stdout.decode())
        assert res["kill0"] != "delivered" and res["kill9"] != "delivered", res
        assert res["listed"] is False and victim.pid not in res["pids"], res
        assert max(res["pids"]) < 1000 and len(res["pids"]) < 20, res["pids"]
        assert victim.poll() is None, "the outside process was killed"
        control = lin.run_python(arm, ["-c", "print(1)"])
        assert control.returncode == 0
    finally:
        victim.kill()
        victim.wait()


# ---------------------------------------------------------------------------- L8, exit 71, git


def fake_bwrap(directory, version, works):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "bwrap"
    path.write_text(
        "#!/bin/sh\n"
        'case "$1" in --version) echo "bubblewrap %s"; exit 0;; esac\n' % version
        + ("exit 0\n" if works else
           'echo "bwrap: No permissions to create new namespace, likely because the kernel does not allow '
           'non-privileged user namespaces." >&2\nexit 1\n'))
    path.chmod(0o755)
    return path


def path_without_bwrap(base, extra=()):
    keep = base / "pathbin"
    keep.mkdir(exist_ok=True)
    for name in ("git", "python3", "sh"):
        found = shutil.which(name)
        if found and not (keep / name).exists():
            os.symlink(found, str(keep / name))
    return os.pathsep.join([str(p) for p in extra] + [str(keep)])


@linux_only
def test_L8_bwrap_missing_is_sandbox_unavailable(lin, monkeypatch):
    monkeypatch.setenv("PATH", path_without_bwrap(lin.base))
    assert shutil.which("bwrap") is None
    for arm in ARMS:
        with pytest.raises(bc("contracts").BloomError) as info:
            bc("sandbox").sandbox_argv(arm, lin.ws(arm), ["/bin/true"], bridge_port=None)
        assert info.value.code == "sandbox_unavailable"


@linux_only
def test_L8_namespaces_refused_is_sandbox_unavailable(lin, monkeypatch):
    fake = fake_bwrap(lin.base / "fakebin", "0.9.0", works=False)
    monkeypatch.setenv("PATH", path_without_bwrap(lin.base, [fake.parent]))
    for arm in ARMS:
        with pytest.raises(bc("contracts").BloomError) as info:
            bc("sandbox").sandbox_argv(arm, lin.ws(arm), ["/bin/true"], bridge_port=None)
        assert info.value.code == "sandbox_unavailable"


@linux_only
@pytest.mark.parametrize("version", ["0.3.3", "0.2.5", "0.1.8"])
def test_L8_bwrap_older_than_0_4_is_sandbox_unavailable(lin, monkeypatch, version):
    fake = fake_bwrap(lin.base / "fakebin", version, works=True)
    monkeypatch.setenv("PATH", path_without_bwrap(lin.base, [fake.parent]))
    with pytest.raises(bc("contracts").BloomError) as info:
        bc("sandbox").sandbox_argv("test", lin.ws("test"), ["/bin/true"])
    assert info.value.code == "sandbox_unavailable"


@linux_only
@pytest.mark.parametrize("version", ["0.4.0", "0.4.1", "0.9.0", "0.10.0", "1.0.0"])
def test_L8_bwrap_0_4_or_later_is_accepted_and_is_the_wrapper_found_on_path(lin, monkeypatch, version):
    fake = fake_bwrap(lin.base / "fakebin", version, works=True)
    monkeypatch.setenv("PATH", path_without_bwrap(lin.base, [fake.parent]))
    argv = bc("sandbox").sandbox_argv("test", lin.ws("test"), ["/bin/true"])
    assert argv[0] == str(fake) and argv[-1] == "/bin/true"


@linux_only
def test_L8_the_run_refuses_before_spending_when_bwrap_is_missing(tmp_path, monkeypatch):
    it = load_integration()
    base = Path(tempfile.mkdtemp(prefix="b", dir="/var/tmp")).resolve()
    monkeypatch.setattr(tempfile, "tempdir", "/var/tmp")
    w = it.World(base, monkeypatch, {"d": {"edits": {"calc.py": it.FIXED}, "requests": 1}, "c": {}})
    try:
        path = path_without_bwrap(base, [w.bin])
        monkeypatch.setenv("PATH", path)
        code, out, err = w.run(w.argv(), env=w.env(PATH=path))
        assert code == 3, (out, err)
        assert "the required sandbox is unavailable; no agent will run." in err
        assert w.provider.chat_requests == [], "a request reached the provider"
        assert w.control.launches == [], "an agent was launched"
        rec_dirs = w.run_dirs()
        for d in rec_dirs:
            rec = json.loads((d / "run.json").read_text()) if (d / "run.json").exists() else {}
            assert rec.get("cost", {}).get("known_microusd", 0) == 0, rec
        w.assert_checkout_untouched()
    finally:
        w.close()
        shutil.rmtree(str(base), ignore_errors=True)


@linux_only
def test_exit_71_keeps_its_meaning_a_bwrap_setup_failure_is_sandbox_failed(lin):
    ws = lin.ws("test")
    shutil.rmtree(str(ws.config))  # a bind source that is gone makes bwrap fail during setup
    with pytest.raises(bc("contracts").BloomError) as info:
        bc("runner").run_test("true", ws, time.monotonic() + 60, time.monotonic)
    assert info.value.code == "sandbox_failed"


@linux_only
def test_exit_71_from_the_test_command_itself_is_a_failed_test_not_a_sandbox_failure(lin):
    res = bc("runner").run_test("exit 71", lin.ws("test"), time.monotonic() + 60, time.monotonic)
    assert (res.status, res.exit_code) == ("failed", 71)


@linux_only
def test_git_needs_no_redirect_on_linux(lin, monkeypatch, tmp_path):
    sandbox, runner = bc("sandbox"), bc("runner")
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    git = dev / "usr" / "bin" / "git"
    git.write_text("#!/bin/sh\nexit 0\n")
    git.chmod(0o755)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    home = tmp_path / "h"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert sandbox.developer_bin() is None
    env = runner._base_env(lin.ws("d"))
    assert env["PATH"] == "/usr/bin:/bin"
    assert not os.path.exists(sandbox.state_bin_dir())
    assert not (home / ".local").exists()


# ---------------------------------------------------------------------------- sandbox_argv on Linux


@linux_only
@pytest.mark.parametrize("arm", ARMS)
def test_sandbox_argv_on_linux_is_a_bwrap_argv_ending_in_the_wrapped_command(lin, arm):
    ws = lin.ws(arm)
    cmd = ["/bin/sh", "-c", "true"]
    argv = bc("sandbox").sandbox_argv(arm, ws, cmd, bridge_port=free_port() if arm != "test" else None)
    assert argv[0] == shutil.which("bwrap")
    assert argv[-3:] == cmd and "--unshare-net" in argv and "--die-with-parent" in argv
    assert one(argv, ["--ro-bind", "/", "/"]) >= 0
    if arm == "test":
        assert not any("netns_forward" in a for a in argv)
    else:
        assert any(a.endswith("netns_forward.py") for a in argv)


# ---------------------------------------------------------------------------- L10, end to end


def load_integration():
    spec = importlib.util.spec_from_file_location("bloomcall_it_world_linux", str(HERE / "test_integration.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def lin_world(monkeypatch):
    it = load_integration()
    base = Path(tempfile.mkdtemp(prefix="b", dir="/var/tmp")).resolve()
    # The fake claude reports to the test over a Unix socket; /tmp is hidden inside the sandbox.
    monkeypatch.setattr(tempfile, "tempdir", "/var/tmp")
    worlds = []

    def make(d=None, c=None):
        w = it.World(base, monkeypatch, {"d": d or {}, "c": c or {}})
        worlds.append(w)
        return w

    make.it = it
    yield make
    for w in worlds:
        w.close()
    shutil.rmtree(str(base), ignore_errors=True)


def assert_no_key_anywhere(it, w, out, err):
    assert w.control.scanned > 0, "no workspace file was scanned"
    assert w.control.leaks == [], w.control.leaks
    texts = {"stdout": out.encode(), "stderr": err.encode()}
    for base in (w.home, w.repo):
        for dirpath, _dirs, files in os.walk(str(base)):
            for name in files:
                p = Path(dirpath) / name
                if not p.is_symlink():
                    texts[str(p)] = p.read_bytes()
    assert any(k.endswith("run.json") for k in texts)
    for where, data in texts.items():
        for key in (it.D_KEY, it.C_KEY):
            assert key.encode() not in data, "%s holds a key" % where


@linux_only
def test_L10_a_green_job_is_resolved_by_darkbloom_through_the_sandbox(lin_world):
    it = lin_world.it
    w = lin_world(d={"edits": {"calc.py": it.FIXED}, "requests": 1, "child": True})
    code, out, err = w.run(w.argv())
    assert code == 0, (out, err)
    assert len(w.control.by_arm("d")) == 1 and w.control.by_arm("c") == []
    rec = w.record()
    assert rec["winner"] == "darkbloom" and rec["result"] == "resolved" and rec["exit_code"] == 0
    assert rec["darkbloom"]["test"]["status"] == "passed" and rec["claude"]["status"] == "not_started"
    assert rec["state"] == "finished" and rec["cleanup"] == "complete"
    assert "Result: resolved by Darkbloom\n" in out
    patch = (w.run_dirs()[0] / "change.patch").read_bytes()
    assert b"+    return a + b" in patch
    assert len(w.provider.chat_requests) >= 1, "the agent's request never crossed the forwarder to the bridge"
    assert w.control.finishes[0]["child"] is not None
    w.assert_checkout_untouched()
    assert_no_key_anywhere(it, w, out, err)


@linux_only
def test_L10_a_red_job_hands_off_to_claude_which_fixes_it(lin_world):
    it = lin_world.it
    w = lin_world(d={"edits": {"calc.py": it.STILL_WRONG}, "requests": 2},
                  c={"edits": {"calc.py": it.FIXED}, "cost": 0.004})
    code, out, err = w.run(w.argv("--apply"))
    assert code == 0, (out, err)
    assert len(w.control.by_arm("d")) == 1 and len(w.control.by_arm("c")) == 1
    rec = w.record()
    assert rec["winner"] == "claude" and rec["handoff_reason"] == "tests_failed"
    assert rec["darkbloom"]["status"] == "tests_failed" and rec["claude"]["status"] == "accepted"
    assert "Result: resolved by Claude\n" in out
    assert err.count(it.HANDOFF) == 1
    assert (w.repo / "calc.py").read_text() == it.FIXED
    assert_no_key_anywhere(it, w, out, err)


@linux_only
def test_L10_a_red_job_without_a_claude_key_ends_unresolved_and_leaves_the_checkout_untouched(lin_world):
    it = lin_world.it
    w = lin_world(d={"edits": {"calc.py": it.STILL_WRONG}, "requests": 1})
    code, out, err = w.run(w.argv(), env=w.env(ANTHROPIC_API_KEY=None))
    assert code == 1, (out, err)
    assert err.count(it.MISSING_NOTICE) == 1
    rec = w.record()
    assert rec["result"] == "unresolved" and rec["winner"] is None and rec["claude"]["status"] == "not_started"
    assert "Result: unresolved\n" in out
    w.assert_checkout_untouched()
    assert w.control.scanned > 0 and w.control.leaks == []
    for data in (out.encode(), err.encode(), (w.run_dirs()[0] / "run.json").read_bytes()):
        assert it.D_KEY.encode() not in data
