"""Run Claude Code headless and the user's test command, each in its own process group.

Spec 0009 sections 4.6, 4.7 and 4.9, RULINGS 25, 34 to 37 and 42. Every child leads a new
process group, runs under the sandbox, gets a minimal environment and a null stdin. The group
is stopped with SIGTERM, then SIGKILL after at most two seconds, at the deadline, on any
exception (KeyboardInterrupt is re-raised) and after a normal exit.
"""
import json
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .contracts import (AgentResult, BloomError, Credentials, Request, TestResult,
                        Workspace, exclusive_lock)
from .limits import claude_allowance
from .sandbox import developer_bin, release_forward, sandbox_argv, state_bin_dir

MODEL = "claude-opus-5-5"
GRACE_SECONDS = 2.0
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
_ENV_KEEP = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TZ", "USER", "LOGNAME")
_SANDBOX_EXIT = 71  # the sandbox (sandbox-exec or bwrap) could not start the program


def build_prompt(task: str, test: str) -> str:
    return (
        "%s\n"
        "\n"
        "The repository is in the current directory.\n"
        "Resolve the task by editing the repository.\n"
        "The test command is:\n"
        "%s\n"
        "Do not commit, push, or change Git configuration.\n"
        "Do not weaken or delete tests to make them pass.\n"
    ) % (task, test)


# ------------------------------------------------------------------ environments


def _checked_dir(path: str, create: bool) -> None:
    """lstat the directory: real, owned by this user, not group- or world-writable."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise BloomError("workspace_failed") from None
        try:
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass  # another process created it first; it is checked below
            st = os.lstat(path)
        except OSError:
            raise BloomError("workspace_failed") from None
    except OSError:
        raise BloomError("workspace_failed") from None
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise BloomError("workspace_failed")


def _real_git_dir(workspace: Workspace) -> Optional[str]:
    """$HOME/.local/state/bloomcall/bin holding exactly one symlink, git, to the developer
    tools' real git, built here outside the sandbox (RULINGS 64, 68).

    /usr/bin/git is an xcrun launcher that cannot write its cache inside the sandbox and re-runs
    xcodebuild on every call. Only git is redirected. Nothing is followed while checking or
    cleaning: lstat, unlink and exclusive creation only.
    """
    devbin = developer_bin()
    if not devbin:
        return None
    real = os.path.join(devbin, "git")
    if not os.path.isfile(real):
        return None
    target = state_bin_dir()
    state = os.path.dirname(target)
    if not os.path.isabs(target):
        raise BloomError("workspace_failed")
    # Parents above the state root are created when missing and not otherwise judged.
    parent = os.path.dirname(state)
    for path in (os.path.dirname(parent), parent):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise BloomError("workspace_failed") from None
    _checked_dir(state, True)
    _checked_dir(target, True)
    with exclusive_lock(state, "bin.lock"):
        try:
            names = os.listdir(target)
            for name in names:
                path = os.path.join(target, name)
                st = os.lstat(path)
                if stat.S_ISDIR(st.st_mode):
                    raise BloomError("workspace_failed")
            for name in names:
                path = os.path.join(target, name)
                if name == "git" and os.path.islink(path) and os.readlink(path) == real:
                    continue
                os.unlink(path)
            link = os.path.join(target, "git")
            if not os.path.lexists(link):
                os.symlink(real, link)
        except BloomError:
            raise
        except OSError:
            raise BloomError("workspace_failed") from None
    return target


def _base_env(workspace: Workspace) -> Dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin")
    gitdir = _real_git_dir(workspace)
    if gitdir:  # RULINGS 62, 64: the real git ahead of the xcrun launcher, and nothing else
        env["PATH"] = os.pathsep.join([gitdir] + env["PATH"].split(os.pathsep))
    env["HOME"] = str(workspace.home)
    env["TMPDIR"] = str(workspace.tmp)
    return env


def _agent_env(arm: str, workspace: Workspace, credentials: Credentials, bridge: Any) -> Dict[str, str]:
    env = _base_env(workspace)
    env["CLAUDE_CONFIG_DIR"] = str(workspace.config)
    # Claude Code keeps scratch files under CLAUDE_CODE_TMPDIR; without it, it uses
    # /tmp/claude-<uid>, which the sandbox denies (found on the first live run).
    env["CLAUDE_CODE_TMPDIR"] = str(workspace.tmp)
    env["TMPPREFIX"] = str(workspace.tmp / "zsh")
    env["DISABLE_TELEMETRY"] = "1"
    env["DISABLE_AUTOUPDATER"] = "1"
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
    # Both arms talk to a loopback server: arm d to the Darkbloom bridge, arm c to the Claude
    # relay (spec 0012). The real Anthropic key never reaches the agent.
    if bridge is None:
        raise BloomError("agent_launch_failed")
    env["ANTHROPIC_BASE_URL"] = bridge.url
    env["ANTHROPIC_API_KEY"] = bridge.client_key
    if arm == "c":  # the only small model the relay allows (RULINGS 80)
        env["ANTHROPIC_SMALL_FAST_MODEL"] = "claude-haiku-5-5"
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = "claude-haiku-5-5"
    return env


def _test_env(workspace: Workspace) -> Dict[str, str]:
    return _base_env(workspace)


def _micro_string(microusd: int) -> str:
    return "%d.%06d" % divmod(int(microusd), 1000000)


def _claude_budget(spend: Any) -> int:
    """The session allowance in microdollars for the c arm (RULINGS 43).

    The cascade sets spend.claude_budget_microusd before launching; without it the allowance
    is derived from available().
    """
    budget = getattr(spend, "claude_budget_microusd", None)
    if isinstance(budget, int) and not isinstance(budget, bool):
        return budget
    return claude_allowance(spend.available())[0]


# ------------------------------------------------------------------ process supervision


def _killpg(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _forwarder_pids(root: int) -> List[int]:
    """Pids of netns_forward.py processes below root (Linux only; none elsewhere)."""
    if not sys.platform.startswith("linux"):
        return []
    parents = {}  # type: Dict[int, int]
    found = []  # type: List[int]
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % name, "rb") as handle:
                stat_text = handle.read().decode("utf-8", "replace")
            parents[int(name)] = int(stat_text.rsplit(")", 1)[1].split()[1])
            with open("/proc/%s/cmdline" % name, "rb") as handle:
                if b"netns_forward.py" in handle.read():
                    found.append(int(name))
        except (OSError, ValueError, IndexError):
            continue
    below = []
    for pid in found:
        seen = pid
        for _ in range(64):
            seen = parents.get(seen, 0)
            if seen == root:
                below.append(pid)
                break
            if seen <= 1:
                break
    return below


def _stop_group(proc: "subprocess.Popen") -> None:
    """SIGTERM the group, wait at most two seconds for every member, then SIGKILL."""
    pgid = proc.pid
    # bwrap dies on SIGTERM and takes its namespace with it at once. On Linux the agent's
    # forwarder gets the signal instead and passes it on, so the two second grace is real.
    targets = _forwarder_pids(pgid)
    if targets:
        for pid in targets:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        end = time.monotonic() + GRACE_SECONDS
        while time.monotonic() < end:
            proc.poll()
            if not _killpg(pgid, 0):
                break
            time.sleep(0.02)
    elif _killpg(pgid, signal.SIGTERM):
        end = time.monotonic() + GRACE_SECONDS
        while time.monotonic() < end:
            proc.poll()
            if not _killpg(pgid, 0):
                break
            time.sleep(0.02)
    _killpg(pgid, signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _launch(argv: List[str], cwd: str, env: Dict[str, str], stdout: Any, stderr: Any,
            code: str, child_mask: Any = ()) -> "subprocess.Popen":
    def unmask() -> None:  # the child must not inherit the blocked signals
        signal.pthread_sigmask(signal.SIG_SETMASK, child_mask)

    try:
        return subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, start_new_session=True,
                                preexec_fn=unmask)
    except (OSError, ValueError):
        raise BloomError(code) from None


def _run_child(argv: List[str], cwd: str, env: Dict[str, str], stdout: Any, stderr: Any,
               code: str, deadline: float, clock: Callable[[], float],
               halt: Optional[Callable[[], bool]] = None) -> Tuple["subprocess.Popen", bool]:
    """Spawn the child with SIGINT and SIGTERM blocked, restore the mask once the child is under
    the supervising try block (RULINGS 52), and wait. Returns (process, deadline expired)."""
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
    restored = [False]

    def restore() -> None:
        if not restored[0]:
            restored[0] = True
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)

    try:
        proc = _launch(argv, cwd, env, stdout, stderr, code, previous)
        expired = _supervise(proc, deadline, clock, halt, restore)
    finally:
        restore()
    return proc, expired


def _supervise(proc: "subprocess.Popen", deadline: float, clock: Callable[[], float],
               halt: Optional[Callable[[], bool]] = None,
               restore: Optional[Callable[[], None]] = None) -> bool:
    """Wait for the child, the deadline or a halt request. True when the deadline expired.

    The group is always stopped before this returns or raises.
    """
    expired = False
    try:
        if restore is not None:
            restore()
        while True:
            if halt is not None and halt():
                break
            remaining = deadline - clock()
            if remaining <= 0:
                expired = proc.poll() is None
                break
            try:
                proc.wait(timeout=min(remaining, 0.1 if halt is not None else 0.25))
                break
            except subprocess.TimeoutExpired:
                continue
    finally:
        _stop_group(proc)
    return expired


def _elapsed_ms(start: float, clock: Callable[[], float]) -> int:
    return max(0, int((clock() - start) * 1000))


def _sandbox_refused(code: Optional[int], errfile: Any) -> bool:
    """The sandbox itself failed to start the program (RULINGS 94).

    sandbox-exec exits 71 and says so first on stderr. bwrap exits 1 and says so first on
    stderr; the command's own exit 71 alone is never a refusal.
    """
    if code is None or code == 0:
        return False
    try:
        errfile.seek(0)
        head = errfile.read(512)
    except OSError:
        return False
    if code == _SANDBOX_EXIT and head.startswith(b"sandbox-exec:"):
        return True
    return sys.platform.startswith("linux") and head.startswith(b"bwrap:")


# ------------------------------------------------------------------ agent


def _parse_result(text: str) -> Optional[Dict[str, Any]]:
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if isinstance(obj, list):
        results = [x for x in obj if isinstance(x, dict) and x.get("type") == "result"]
        obj = results[-1] if results else None
    if not isinstance(obj, dict) or obj.get("type") != "result":
        return None
    if not isinstance(obj.get("is_error"), bool):
        return None
    return obj


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _cost_microusd(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        micro = (Decimal(str(value)) * 1000000).to_integral_value(rounding="ROUND_CEILING")
    except InvalidOperation:
        return None
    return int(micro) if micro >= 0 else None


def _latch(bridge: Any, name: str) -> bool:
    flag = getattr(bridge, name, False)
    if callable(flag):
        flag = flag()
    return flag is True


def _leak_detected(bridge: Any) -> bool:
    return _latch(bridge, "leak_detected")


LATCH_GRACE = 0.5


def _latch_halt(bridge: Any, clock: Callable[[], float]) -> Callable[[], bool]:
    """Halt once a latch has been set for LATCH_GRACE seconds, so the 529 that answers the
    request that set it reaches the agent first."""
    seen = []  # type: List[float]

    def halt() -> bool:
        if not any(_latch(bridge, n) for n in ("accounting_error", "budget_denied", "leak_detected")):
            return False
        if not seen:
            seen.append(clock())
        return clock() - seen[0] >= LATCH_GRACE

    return halt


def run_agent(arm: str, request: Request, workspace: Workspace, credentials: Credentials,
              bridge: Any, spend: Any, deadline: float,
              clock: Callable[[], float]) -> AgentResult:
    if arm not in ("d", "c"):
        raise BloomError("agent_launch_failed")
    if bridge is None:
        raise BloomError("agent_launch_failed")
    start = clock()
    if deadline - start <= 0:
        return AgentResult("wall_limit", None, None, 0, None)
    env = _agent_env(arm, workspace, credentials, bridge)
    claude = shutil.which("claude", path=env["PATH"])
    if claude is None:
        raise BloomError("agent_launch_failed")
    argv = [claude, "-p", build_prompt(request.task, request.test), "--bare",
            "--output-format", "json", "--max-turns", str(request.limits.turns),
            "--allowedTools", "Bash", "Edit", "Write", "Read", "Glob", "Grep", "MultiEdit", "TodoWrite",
            "--model", MODEL,
            "--disallowedTools", "WebSearch", "WebFetch"]
    if arm == "c":
        argv += ["--max-budget-usd", _micro_string(_claude_budget(spend))]
    port = urlsplit(bridge.url).port
    command = sandbox_argv(arm, workspace, argv, bridge_port=port)
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc, expired = _run_child(command, str(workspace.root), env, out, err,
                                       "agent_launch_failed", deadline, clock,
                                       _latch_halt(bridge, clock))
            elapsed = _elapsed_ms(start, clock)
            code = proc.returncode
            if _sandbox_refused(code, err):
                raise BloomError("sandbox_failed")
            out.seek(0)
            text = out.read(MAX_OUTPUT_BYTES).decode("utf-8", "replace")
    finally:
        release_forward(workspace)  # the host forwarder lives as long as the attempt's agent
    if _latch(bridge, "accounting_error"):
        return AgentResult("accounting_error", code, None, elapsed, None)
    if _latch(bridge, "budget_denied"):
        return AgentResult("budget_limit", code, None, elapsed, None)
    parsed = _parse_result(text)
    turns = None  # type: Optional[int]
    reported = None  # type: Optional[int]
    if parsed is not None:
        turns = _int_or_none(parsed.get("num_turns"))
        if arm == "c":
            reported = _cost_microusd(parsed.get("total_cost_usd"))
    if parsed is not None and parsed.get("subtype") == "error_max_turns":
        status = "turn_limit"
    elif expired:
        if sys.platform.startswith("linux") and code is not None and 128 < code < 160:
            code = 128 - code  # the forwarder reports a signal as 128+N; the record keeps -N
        return AgentResult("wall_limit", code, None, elapsed, None)
    elif arm == "d" and _leak_detected(bridge):
        status = "tool_leak"
    elif parsed is None or code != 0 or parsed["is_error"] or parsed.get("subtype") != "success":
        status = "agent_error"
    else:
        status = "completed"
    return AgentResult(status, code, turns, elapsed, reported)


# ------------------------------------------------------------------ tests


def run_test(command: str, workspace: Workspace, deadline: float,
             clock: Callable[[], float]) -> TestResult:
    start = clock()
    if deadline - start <= 0:
        return TestResult("timeout", None, 0)
    argv = sandbox_argv("test", workspace, ["/bin/sh", "-c", command])
    with tempfile.TemporaryFile() as err:
        proc, expired = _run_child(argv, str(workspace.root), _test_env(workspace),
                                   subprocess.DEVNULL, err, "test_launch_failed", deadline, clock)
        elapsed = _elapsed_ms(start, clock)
        code = proc.returncode
        if not expired and _sandbox_refused(code, err):
            raise BloomError("sandbox_failed")
    if expired:
        return TestResult("timeout", None, elapsed)
    if code == 0:
        return TestResult("passed", 0, elapsed)
    return TestResult("failed", code, elapsed)


__all__ = ["build_prompt", "run_agent", "run_test"]
