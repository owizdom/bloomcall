"""Regression tests for the Opus review of the Linux sandbox (RULINGS 96 to 100).

  96  the in-namespace forwarder runs under os.path.realpath(sys.executable)
  97  hidden paths win over tool binds; a tool dir that is or contains a hidden path is dropped
  98  every arm gets a fresh tmpfs over /run, /var/run, /var/tmp and /var/lib/docker
  99  start_socket_forward(...).stop() leaves no thread behind
  100 the "bwrap:" stderr check in _sandbox_refused applies only on Linux

Tests that execute bwrap are linux_only (deselected elsewhere, conftest.py). The rest run on
every platform. The helpers come from tests/test_linux_sandbox.py.
"""
import io
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pytest

from tests import test_linux_sandbox as L
from tests.test_linux_sandbox import close_every_echo  # noqa: F401  (autouse: joins every Echo)

linux_only = pytest.mark.linux_only
bc = L.bc
G = L.G


# ------------------------------------------------------------------------------ helpers


def real_python():
    return os.path.realpath(sys.executable)


def ro_binds(argv):
    """[(index, source, destination)] for every --ro-bind."""
    return [(i, argv[i + 1], argv[i + 2]) for i, a in enumerate(argv[:-2]) if a == "--ro-bind"]


def run_in(lin, arm, argv, port=None, timeout=60):
    ws = lin.ws(arm)
    full = bc("sandbox").sandbox_argv(arm, ws, argv, bridge_port=port)
    return subprocess.run(full, cwd=str(ws.root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


# ------------------------------------------------------------------------------ ruling 96


def test_R96_the_forwarder_argv_uses_the_realpath_of_the_interpreter(tmp_path, monkeypatch):
    link = tmp_path / "pipx-python"
    link.symlink_to(real_python())
    monkeypatch.setattr(sys, "executable", str(link))
    f = L.fake_ws(tmp_path / "w")
    for arm in ("d", "c"):
        argv = L.build(f, arm)
        i = argv.index("-I")
        assert argv[i - 1] == real_python(), "the forwarder runs under %s" % argv[i - 1]
        assert str(link) not in argv


@linux_only
@pytest.mark.parametrize("arm", ["d", "c"])
def test_R96_an_interpreter_symlinked_from_the_hidden_home_still_starts_the_agent_arm(arm, monkeypatch):
    lin = L.Lin()
    echo = L.Echo()
    holder = lin.real_home / (".bcl-r96-%s" % uuid.uuid4().hex[:6])
    try:
        holder.mkdir()
        link = holder / "python3"
        link.symlink_to(real_python())
        monkeypatch.setattr(sys, "executable", str(link))
        ws = lin.ws(arm)
        probe = lin.probe(ws, "relay_probe.py")
        proc = run_in(lin, arm, [real_python(), probe, str(echo.port)], port=echo.port)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.decode().strip() == "ping", (proc.stdout, proc.stderr)
        proc = run_in(lin, arm, ["/bin/echo", "agent-ran"], port=echo.port)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.decode().strip() == "agent-ran"
    finally:
        bc("sandbox").release_forward(lin.ws(arm))
        shutil_rm(holder)
        echo.close()
        lin.cleanup()


def shutil_rm(path):
    import shutil
    shutil.rmtree(str(path), ignore_errors=True)


# ------------------------------------------------------------------------------ ruling 97


def test_R97_a_tool_dir_that_is_or_contains_a_hidden_path_is_dropped(tmp_path):
    f = L.fake_ws(tmp_path)
    base = tmp_path.resolve()
    keep = str(f.tool_outside)
    tools = [str(f.run), str(f.checkout), str(f.gitdir), str(base), keep, "/usr/bin"]
    for arm in ("d", "c", "test"):
        argv = L.build(f, arm, tools=tools)
        sources = [src for _, src, _ in ro_binds(argv)]
        for bad in (str(f.run), str(f.checkout), str(f.gitdir), str(base)):
            assert bad not in sources, "tool dir %s is bound read-only (arm %s)" % (bad, arm)
        assert keep in sources and "/usr/bin" in sources, sources


def test_R97_tool_binds_come_before_the_hidden_path_mounts(tmp_path):
    f = L.fake_ws(tmp_path)
    keep = str(f.tool_outside)
    for arm in ("d", "c", "test"):
        argv = L.build(f, arm, tools=[keep, "/usr/bin"])
        tool_idx = [i for i, src, dst in ro_binds(argv) if src == dst and src in (keep, "/usr/bin")]
        assert len(tool_idx) == 2, argv
        hidden_idx = [L.one(argv, ["--tmpfs", str(p)]) for p in (f.real_home, f.run, f.checkout)]
        assert max(tool_idx) < min(hidden_idx), "a tool bind comes after a hidden path mount: %r" % argv
        own = [L.one(argv, ["--bind", str(p), str(p)]) for p in (f.root, f.config, f.tmp, f.wshome)]
        assert max(hidden_idx) < min(own)


@linux_only
@pytest.mark.parametrize("arm", ["d", "c", "test"])
def test_R97_a_checkout_bin_on_path_does_not_expose_the_checkout_or_its_git_directory(arm, monkeypatch):
    lin = World97()
    echo = L.Echo()
    try:
        monkeypatch.setattr(bc("sandbox"), "_real_home", lambda: str(lin.real_home))
        monkeypatch.setenv("PATH", "%s:%s" % (lin.repo_path / "bin", os.environ["PATH"]))
        # The toolchain rule would have bound the checkout itself back: the premise of the test.
        assert str(lin.repo_path) in bc("sandbox")._tool_dirs(str(lin.real_home))
        repo = str(lin.repo_path)
        script = ('R="%s"; for p in README.md .git/HEAD .git/config bin; do '
                  'if cat "$R/$p" >/dev/null 2>&1 || [ -e "$R/$p" ]; then echo "LEAK:$p"; fi; done; '
                  'if ls "$R/.git" >/dev/null 2>&1; then echo LEAK:gitls; fi; '
                  'if [ -n "$(ls -A "$R" 2>/dev/null)" ]; then echo LEAK:listing; fi; echo DONE' % repo)
        port = echo.port if arm != "test" else None
        proc = run_in(lin, arm, ["/bin/sh", "-c", script], port=port)
        out = proc.stdout.decode()
        assert proc.returncode == 0 and "DONE" in out, (proc.returncode, out, proc.stderr)
        assert "LEAK" not in out, out
        assert (lin.repo_path / "README.md").read_text() not in out
    finally:
        if arm != "test":
            bc("sandbox").release_forward(lin.ws(arm))
        echo.close()
        lin.cleanup()


class World97(L.Lin):
    """Like Lin, but the checkout sits two levels under a home directory that holds the state,
    so that a <checkout>/bin entry on PATH makes _tool_dirs add the checkout as well."""

    def __init__(self):
        self.base = Path(tempfile.mkdtemp(prefix="b", dir="/var/tmp")).resolve()
        self.real_home = self.base / "h"
        self.repo_path = G.make_repo(self.real_home / "code" / "proj")
        (self.repo_path / "bin").mkdir()
        self.state = self.real_home / ".local" / "state" / "bloomcall"
        (self.state / "runs").mkdir(parents=True)
        self.run_dir = self.state / "runs" / "r1"
        self.run_dir.mkdir()
        (self.run_dir / "run.json").write_text("{}")
        w = bc("workspace")
        self.repo = w.inspect_repository(self.repo_path)
        self.attempts = {arm: w.create_workspace(self.repo, self.run_dir, arm) for arm in ("d", "c")}
        for ws in self.attempts.values():
            import shutil
            shutil.copytree(str(L.FIX), str(ws.home / "probes"))
        self.created = []


# ------------------------------------------------------------------------------ ruling 98


class UnixListener(object):
    def __init__(self, path):
        self.path = str(path)
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(self.path)
        self.srv.listen(4)
        self.srv.settimeout(0.1)
        self.accepted = 0
        self._stop = False
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self._stop:
            try:
                c, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accepted += 1
            c.close()

    def close(self):
        self._stop = True
        self.thread.join(5)
        self.srv.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def host_socket_dirs():
    """Directories on the host where this user can make a Unix socket and the sandbox must hide one."""
    dirs = ["/var/tmp", "/dev/shm", "/run", "/var/lib/docker"]
    if os.path.isdir("/var/run") and os.path.realpath("/var/run") != os.path.realpath("/run"):
        dirs.append("/var/run")
    return [d for d in dirs if os.path.isdir(d) and os.access(d, os.W_OK | os.X_OK)]


CONNECT = ("import socket,sys\n"
           "s=socket.socket(socket.AF_UNIX)\n"
           "s.settimeout(5)\n"
           "try:\n"
           "    s.connect(sys.argv[1]); s.sendall(b'x'); print('CONNECTED')\n"
           "except OSError as e:\n"
           "    print('BLOCKED:' + type(e).__name__)\n")


@linux_only
@pytest.mark.parametrize("arm", ["test", "d", "c"])
def test_R98_a_host_unix_socket_is_unreachable_from_every_arm(arm):
    lin = L.Lin()
    echo = L.Echo()
    listeners = []
    try:
        for d in host_socket_dirs():
            listeners.append(UnixListener(os.path.join(d, "bc98-%s.sock" % uuid.uuid4().hex[:8])))
        assert any(l.path.startswith("/var/tmp/") for l in listeners)
        port = echo.port if arm != "test" else None
        for l in listeners:
            proc = run_in(lin, arm, [L.PY, "-c", CONNECT, l.path], port=port)
            assert proc.returncode == 0, proc.stderr
            out = proc.stdout.decode().strip()
            assert out.startswith("BLOCKED"), "%s reached from the %s arm: %s" % (l.path, arm, out)
        time.sleep(0.2)
        for l in listeners:
            assert l.accepted == 0, "the host listener at %s accepted a connection" % l.path
    finally:
        if arm != "test":
            bc("sandbox").release_forward(lin.ws(arm))
        for l in listeners:
            l.close()
        echo.close()
        lin.cleanup()


@linux_only
@pytest.mark.parametrize("arm", ["test", "d", "c"])
def test_R98_run_and_var_run_are_empty_tmpfs_apart_from_the_forwarders_directory(arm):
    lin = L.Lin()
    echo = L.Echo()
    try:
        port = echo.port if arm != "test" else None
        script = ('echo "RUN:$(ls -A /run | tr "\\n" " ")"; '
                  'if [ -e /var/run ]; then echo "VARRUN:$(ls -A /var/run | tr "\\n" " ")"; fi; '
                  'grep -c " /run tmpfs " /proc/self/mountinfo; echo DONE')
        proc = run_in(lin, arm, ["/bin/sh", "-c", script], port=port)
        out = proc.stdout.decode()
        assert proc.returncode == 0 and "DONE" in out, (proc.returncode, out, proc.stderr)
        want = "bloomcall" if arm != "test" else ""
        lines = {l.split(":", 1)[0]: l.split(":", 1)[1].strip() for l in out.splitlines() if l.startswith(("RUN:", "VARRUN:"))}
        assert lines["RUN"] == want, "/run holds %r inside the %s arm" % (lines["RUN"], arm)
        if "VARRUN" in lines:
            assert lines["VARRUN"] == want, "/var/run holds %r inside the %s arm" % (lines["VARRUN"], arm)
    finally:
        if arm != "test":
            bc("sandbox").release_forward(lin.ws(arm))
        echo.close()
        lin.cleanup()


@linux_only
@pytest.mark.parametrize("arm", ["d", "c"])
def test_R98_the_agent_arm_still_reaches_its_bridge_port(arm):
    lin = L.Lin()
    echo, other = L.Echo(), L.Echo()
    try:
        probe = lin.probe(lin.ws(arm), "relay_probe.py")
        proc = run_in(lin, arm, [L.PY, probe, str(echo.port)], port=echo.port)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.decode().strip() == "ping", (proc.stdout, proc.stderr)
        assert other.count == 0
    finally:
        bc("sandbox").release_forward(lin.ws(arm))
        echo.close()
        other.close()
        lin.cleanup()


# ------------------------------------------------------------------------------ ruling 99


def test_R99_stopping_the_host_forwarder_leaves_no_thread_behind():
    d = L.short_dir("bcr")
    try:
        before = threading.active_count()
        handle = bc("sandbox").start_socket_forward(L.free_port(), str(d / "s"))
        assert threading.active_count() > before, "the forwarder started no thread"
        handle.stop()
        deadline = time.time() + 2
        while threading.active_count() > before and time.time() < deadline:
            time.sleep(0.02)
        assert threading.active_count() == before, [t.name for t in threading.enumerate()]
    finally:
        shutil_rm(d)


# ------------------------------------------------------------------------------ ruling 100


def refused(monkeypatch, platform, code, text):
    monkeypatch.setattr(sys, "platform", platform)
    return bc("runner")._sandbox_refused(code, io.BytesIO(text))


def test_R100_on_macos_a_bwrap_prefixed_stderr_is_not_a_sandbox_refusal(monkeypatch):
    assert refused(monkeypatch, "darwin", 1, b"bwrap: Can't mount proc\n") is False
    assert refused(monkeypatch, "darwin", 71, b"bwrap: something\n") is False


def test_R100_on_linux_a_bwrap_prefixed_stderr_is_a_sandbox_refusal(monkeypatch):
    assert refused(monkeypatch, "linux", 1, b"bwrap: Can't mount proc\n") is True


def test_R100_macos_keeps_the_old_sandbox_exec_check(monkeypatch):
    assert refused(monkeypatch, "darwin", 71, b"sandbox-exec: execvp() failed\n") is True
    assert refused(monkeypatch, "darwin", 71, b"the tests said so\n") is False
    assert refused(monkeypatch, "darwin", 0, b"sandbox-exec: x\n") is False
