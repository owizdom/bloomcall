"""Sandbox for the agents and the user's test command: sandbox-exec on macOS, bwrap on Linux.

Spec 0009 section 4.5. The profile is derived from the Experiment 2 profile. Reads are closed
outside the attempt's own directories, the toolchain and the system; writes are open only inside
the attempt; the original checkout, the shared Git administration directory, the other attempt
and the run record are denied; the network depends on the arm:

  d     loopback to the attempt's own bridge only
  c     loopback to the attempt's own Claude relay only (spec 0012); no direct Anthropic access
  test  none

On Linux (spec 0014) linux_argv builds the bubblewrap command with the same rules.
"""
import atexit
import os
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .contracts import BloomError, Workspace

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
ARMS = ("d", "c", "test")
_MISSING = "/nonexistent-bloomcall-path"

_HEAD = """(version 1)
;; Later rules win. Order: allow everything, close reads, re-allow toolchain, deny the
;; protected trees, re-allow the attempt's own directories.
(allow default)

(deny file-read* (subpath (param "REAL_HOME")))
(deny file-read*
  (subpath "/private/tmp")
  (subpath "/private/var/folders")
  (subpath "/Users/Shared")
  (subpath "/Volumes"))
"""

_TOOLS = """(allow file-read* (subpath (param "TOOL_%d")))
"""

_PROTECT = """
(deny file-read*
  (subpath (param "RUNROOT"))
  (subpath (param "CHECKOUT"))
  (subpath (param "GITDIR")))
(allow file-read*
  (subpath (param "WORK"))
  (subpath (param "CFG"))
  (subpath (param "TMP"))
  (subpath (param "WSHOME")))
;; Directory entries on the way down (stat only) so path resolution works.
(allow file-read-metadata)

;; Writes: only the attempt's own directories and /dev. Symbolic links are resolved by the
;; kernel before matching, so a link leaving the workspace is denied.
(deny file-write*)
(allow file-write*
  (subpath (param "WORK"))
  (subpath (param "CFG"))
  (subpath (param "TMP"))
  (subpath (param "WSHOME"))
  (subpath "/dev"))
;; The worktree's .git entry is never writable: not written, unlinked or renamed.
(deny file-write* (literal (param "WORKGIT")))

;; Network. Unix sockets stay allowed; the DNS resolver socket only for the direct arm.
(deny network*)
(allow network* (remote unix-socket))
"""

_NET_NONE = """(deny network* (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))
(deny network* (remote unix-socket (path-literal "/var/run/mDNSResponder")))
"""

_NET_LOOPBACK = """(allow network* (remote ip "localhost:%s"))
(allow network-bind (local ip "localhost:*"))
(allow network-inbound (local ip "localhost:*"))
""" + _NET_NONE

_TAIL = """(deny mach-lookup (global-name "com.apple.coreservices.launchservicesd"))

;; Signals only within the sandboxed tree.
(deny signal)
(allow signal (target self))
(allow signal (target same-sandbox))

;; App launching and Apple Events.
(deny appleevent-send)
(deny mach-lookup
  (global-name "com.apple.coreservices.appleevents")
  (global-name "com.apple.coreservices.launchservicesd")
  (global-name-prefix "com.apple.lsd.")
  (global-name "com.apple.CoreServices.coreservicesd"))
(deny process-exec* (literal "/usr/bin/osascript"))
(deny process-exec* (literal "/usr/bin/osacompile"))
"""


def _real(path: str) -> str:
    return os.path.realpath(path)


def _real_home() -> str:
    try:
        return _real(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return _real(os.path.expanduser("~"))


def _git_locations(root: Path):
    """(original checkout, shared git directory) behind a linked worktree, or placeholders."""
    try:
        text = (root / ".git").read_text()
    except (OSError, UnicodeDecodeError):
        return _MISSING, _MISSING
    if not text.startswith("gitdir:"):
        return _MISSING, _MISSING
    admin = Path(text.split(":", 1)[1].strip())
    common = admin.parent.parent  # <common>/worktrees/<name>
    checkout = common.parent if common.name == ".git" else common
    return _real(str(checkout)), _real(str(common))


_cached = []  # type: list


def _developer_dir() -> Optional[str]:
    """The selected developer directory, asked once per process (RULINGS 69).

    The answer is reused while subprocess.run is the same function, so a test that replaces it
    gets a fresh lookup.
    """
    if sys.platform.startswith("linux"):
        return None
    run = subprocess.run
    if _cached and _cached[0][0] is run:
        return _cached[0][1]
    value = _xcode_select()
    _cached[:] = [(run, value)]
    return value


def _xcode_select() -> Optional[str]:
    """Ask xcode-select outside the sandbox. None when there is none."""
    try:
        done = subprocess.run(["/usr/bin/xcode-select", "-p"], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", "replace").strip() or None


def developer_bin() -> Optional[str]:
    """usr/bin under the developer directory: the real git, python3 and compilers.

    /usr/bin/git and its neighbours are xcrun launchers that cache their lookup in the user's
    temp directory. The sandbox denies that write, so each call would re-run xcodebuild to find
    the tool (RULINGS 62). Children get this directory ahead of /usr/bin instead.
    """
    if sys.platform.startswith("linux"):
        return None
    path = _developer_dir()
    if not path or not os.path.isabs(path):
        return None
    candidate = os.path.join(path, "usr", "bin")
    return candidate if os.path.isdir(candidate) else None


def state_bin_dir() -> str:
    """$HOME/.local/state/bloomcall/bin: the tool's own git directory (RULINGS 68)."""
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".local", "state", "bloomcall", "bin")


def _tool_dirs(home: str) -> List[str]:
    """Read-only toolchain locations: PATH entries, the interpreters' prefixes, uv's store."""
    dirs = []  # type: List[str]

    def add(path: Optional[str]) -> None:
        if path and os.path.isdir(path):
            real = _real(path)
            if real not in dirs and real != home:
                dirs.append(real)

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        add(entry)
        real = _real(entry)
        parent = os.path.dirname(real)
        # Virtualenvs and version-manager prefixes keep their libraries beside bin/.
        if os.path.basename(real) == "bin" and real.startswith(home + os.sep):
            if parent.count(os.sep) - home.count(os.sep) >= 2:
                add(parent)
    for name in ("claude", "python3", "node"):
        found = shutil.which(name)
        if not found:
            continue
        target = _real(found)
        add(os.path.dirname(target))
        if name != "claude" and os.path.basename(os.path.dirname(target)) == "bin":
            add(os.path.dirname(os.path.dirname(target)))
    add(os.path.join(home, ".local", "share", "uv"))
    add(developer_bin())
    add(state_bin_dir())  # read-only: it is outside every allowed write path
    return dirs


def sandbox_argv(arm: str, workspace: Workspace, argv: Sequence[str],
                 bridge_port: Optional[int] = None) -> List[str]:
    """Wrap argv for the d agent, the c agent or the user's tests.

    bridge_port, when given, narrows the d and c arms' loopback access to that one port.
    """
    if arm not in ARMS:
        raise BloomError("sandbox_failed")
    if sys.platform.startswith("linux"):
        bwrap = _find_bwrap()
        if arm != "test" and bridge_port:
            # RULINGS 92: the forwarder's socket lives in a short directory of its own.
            return linux_argv(arm, workspace, argv, bridge_port=bridge_port,
                              socket_path=_INSIDE_SOCKET, socket_dir=_attach_forward(workspace, bridge_port),
                              bwrap=bwrap)
        # Without a port an agent arm has no forwarder and so no network at all.
        return linux_argv(arm, workspace, argv, bwrap=bwrap)
    if not os.access(SANDBOX_EXEC, os.X_OK):
        raise BloomError("sandbox_unavailable")
    home = _real_home()
    root = Path(workspace.root)
    checkout, gitdir = _git_locations(root)
    params = {
        "REAL_HOME": home,
        "WORK": _real(str(workspace.root)),
        "WORKGIT": os.path.join(_real(str(workspace.root)), ".git"),
        "CFG": _real(str(workspace.config)),
        "TMP": _real(str(workspace.tmp)),
        "WSHOME": _real(str(workspace.home)),
        "RUNROOT": _real(str(root.parent.parent)),
        "CHECKOUT": checkout,
        "GITDIR": gitdir,
    }  # type: Dict[str, str]
    tools = _tool_dirs(home)
    profile = _HEAD
    for i, path in enumerate(tools):
        params["TOOL_%d" % i] = path
        profile += _TOOLS % i
    profile += _PROTECT
    if arm in ("d", "c"):
        port = str(int(bridge_port)) if bridge_port else "*"
        profile += _NET_LOOPBACK % port
    else:
        profile += _NET_NONE
    profile += _TAIL
    out = [SANDBOX_EXEC, "-p", profile]
    for key in sorted(params):
        out += ["-D", "%s=%s" % (key, params[key])]
    return out + [str(a) for a in argv]


FORWARDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "netns_forward.py")


def _find_bwrap():
    import re
    found = shutil.which("bwrap")
    if not found:
        raise BloomError("sandbox_unavailable")
    try:
        v = subprocess.run([found, "--version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
        m = re.search(rb"(\d+)\.(\d+)", v.stdout)
        if v.returncode != 0 or not m or (int(m.group(1)), int(m.group(2))) < (0, 4):
            raise BloomError("sandbox_unavailable")
        probe = subprocess.run([found, "--unshare-user", "--unshare-pid", "--unshare-net", "--ro-bind", "/", "/", "true"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise BloomError("sandbox_unavailable") from None
    if probe.returncode != 0:
        raise BloomError("sandbox_unavailable")
    return found


def linux_argv(arm, workspace, argv, *, bridge_port=None, socket_path=None, home=None, tools=None,
               bwrap="/usr/bin/bwrap", socket_dir=None):
    """The bubblewrap argv for one arm. Pure: it touches nothing and runs nothing.

    socket_dir, when given, is the host directory holding the forwarder's socket; it is bound
    read-only at /run/bloomcall (RULINGS 92) and socket_path names the socket as seen inside.
    """
    if arm not in ARMS:
        raise BloomError("sandbox_failed")
    home = _real(home) if home else _real_home()
    tools = _tool_dirs(home) if tools is None else tools
    root = Path(workspace.root)
    checkout, gitdir = _git_locations(root)
    work = _real(str(root))
    own = [work, _real(str(workspace.config)), _real(str(workspace.tmp)), _real(str(workspace.home))]
    runroot = _real(str(root.parent.parent))
    forwarding = arm != "test" and bool(bridge_port) and bool(socket_path)
    python = _real(sys.executable) if forwarding else None
    out = [bwrap, "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-net", "--new-session",
           "--die-with-parent", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev",
           "--bind", own[2], "/tmp"]
    # RULINGS 98: system directories that can hold a Unix socket are fresh tmpfs, remounted
    # read-only at the end. They come before the tool binds and the attempt's own binds so
    # that anything of those lying under /var/tmp is bound back on top.
    system = []
    for p in ("/run", "/var/run", "/var/tmp", "/var/lib/docker"):
        real = _real(p)
        if os.path.isdir(real) and real not in system:
            system.append(real)
    if forwarding and socket_dir and "/run" not in system:
        system.append("/run")
    for p in system:
        out += ["--tmpfs", p]
    # RULINGS 91 and 97: every hidden path is a tmpfs, remounted read-only once the attempt's
    # own directories are bound back into it. Tool binds outside the home come first, so a
    # hidden path always wins; a tool dir that is or contains a hidden path is dropped.
    hidden = [home]
    for p in (runroot, checkout, gitdir):
        if p != _MISSING and not any(p == h or p.startswith(h + "/") for h in hidden):
            hidden.append(p)
    covered = [p for p in (runroot, checkout, gitdir) if p != _MISSING]
    kept = []
    wanted = list(tools)
    if python:
        wanted.append(os.path.dirname(python))
    for t in wanted:
        if t in kept or t == home:
            continue
        if any(t == h or h.startswith(t.rstrip("/") + "/") or t.startswith(h + "/") for h in covered):
            continue
        kept.append(t)
    inside = [t for t in kept if t.startswith(home + "/")]
    for t in kept:
        if t not in inside:
            out += ["--ro-bind", t, t]
    for p in hidden:
        out += ["--tmpfs", p]
    for t in inside:
        out += ["--ro-bind", t, t]
    for p in own:
        out += ["--bind", p, p]
    if os.path.lexists(work + "/.git"):  # a bind needs its source; a tree without .git has none to protect
        out += ["--ro-bind", work + "/.git", work + "/.git"]
    wrap = []
    if forwarding:
        out += ["--ro-bind", FORWARDER, FORWARDER]
        if socket_dir:
            out += ["--ro-bind", socket_dir, _INSIDE_DIR]
        wrap = [python, "-I", FORWARDER, "--port", str(int(bridge_port)), "--socket", socket_path, "--"]
    for p in hidden + system:
        out += ["--remount-ro", p]
    return out + ["--"] + wrap + [str(a) for a in argv]


_INSIDE_DIR = "/run/bloomcall"
_INSIDE_SOCKET = _INSIDE_DIR + "/s"
_forwards = {}  # real attempt tmp -> [(handle, host directory)]


def _attach_forward(workspace, port):
    """Start a host forwarder in a short directory of its own; returns that directory (RULINGS 92)."""
    directory = tempfile.mkdtemp(prefix="bc-")
    try:
        handle = start_socket_forward(port, os.path.join(directory, "s"))
    except OSError:
        shutil.rmtree(directory, ignore_errors=True)
        raise BloomError("sandbox_failed") from None
    _forwards.setdefault(_real(str(workspace.tmp)), []).append((handle, directory))
    return directory


def release_forward(workspace) -> None:
    """Stop the attempt's host forwarders and remove their directories. Safe to repeat."""
    for handle, directory in _forwards.pop(_real(str(workspace.tmp)), []):
        handle.stop()
        shutil.rmtree(directory, ignore_errors=True)


def _release_all() -> None:
    for key in list(_forwards):
        for handle, directory in _forwards.pop(key):
            handle.stop()
            shutil.rmtree(directory, ignore_errors=True)


atexit.register(_release_all)


class _Forward(object):
    def __init__(self, srv, path, thread=None):
        self.srv, self.path, self.thread = srv, path, thread
        self.stopped = False

    def stop(self):
        self.stopped = True
        try:
            self.srv.shutdown(socket.SHUT_RDWR)  # wakes the accept thread on Linux
        except OSError:
            pass
        try:  # macOS does not wake accept on shutdown or close; a connection does
            wake = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            wake.settimeout(1)
            wake.connect(self.path)
            wake.close()
        except OSError:
            pass
        if self.thread is not None:
            self.thread.join(5)
        try:
            self.srv.close()
        except OSError:
            pass
        try:
            os.unlink(self.path)
        except OSError:
            pass


def start_socket_forward(port, socket_path):
    try:
        os.unlink(socket_path)
    except OSError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(socket_path)
    srv.listen(32)

    def pump(a, b):
        try:
            while True:
                d = a.recv(65536)
                if not d:
                    break
                b.sendall(d)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def serve(c):
        try:
            up = socket.create_connection(("127.0.0.1", port), timeout=10)
        except OSError:
            c.close()
            return
        up.settimeout(None)
        threading.Thread(target=pump, args=(c, up), daemon=True).start()
        pump(up, c)
        c.close(); up.close()

    handle_box = []

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            if handle_box and handle_box[0].stopped:
                c.close()
                return
            threading.Thread(target=serve, args=(c,), daemon=True).start()

    thread = threading.Thread(target=loop, daemon=True)
    handle = _Forward(srv, socket_path, thread)
    handle_box.append(handle)
    thread.start()
    return handle


__all__ = ["sandbox_argv", "linux_argv", "start_socket_forward", "release_forward", "SANDBOX_EXEC",
           "state_bin_dir"]
