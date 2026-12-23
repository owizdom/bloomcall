"""macOS sandbox-exec profile for the agents and the user's test command.

Spec 0009 section 4.5. The profile is derived from the Experiment 2 profile. Reads are closed
outside the attempt's own directories, the toolchain and the system; writes are open only inside
the attempt; the original checkout, the shared Git administration directory, the other attempt
and the run record are denied; the network depends on the arm:

  d     loopback to the attempt's own bridge only
  c     outbound TCP 443 and DNS only (Claude Code talking to Anthropic)
  test  none
"""
import os
import pwd
import shutil
import subprocess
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

_NET_DIRECT = """(allow network-outbound (remote tcp "*:443"))
(allow network-outbound (remote udp "*:53"))
"""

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

    bridge_port, when given, narrows the d arm's loopback access to that one port.
    """
    if arm not in ARMS:
        raise BloomError("sandbox_failed")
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
    if arm == "d":
        port = str(int(bridge_port)) if bridge_port else "*"
        profile += _NET_LOOPBACK % port
    elif arm == "c":
        profile += _NET_DIRECT
    else:
        profile += _NET_NONE
    profile += _TAIL
    out = [SANDBOX_EXEC, "-p", profile]
    for key in sorted(params):
        out += ["-D", "%s=%s" % (key, params[key])]
    return out + [str(a) for a in argv]


__all__ = ["sandbox_argv", "SANDBOX_EXEC", "state_bin_dir"]
