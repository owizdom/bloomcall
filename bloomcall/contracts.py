"""Shared interfaces between tracks (spec 0009, draft 1 section 4.3)."""
import contextlib
import fcntl
import os
import stat
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

VERSION = "0.1.0"

# code -> (exit code, text). Draft 1 section 4.14 plus unreadable_key_file
# (RULINGS.md, ruling 1). Every error line is "bloomcall: " + text.
ERRORS = {
    "invalid_arguments": (2, "invalid arguments; run bloomcall --help."),
    "invalid_task": (2, "TASK must contain 1 to 32768 UTF-8 bytes of nonblank text."),
    "invalid_test": (2, "--test must contain 1 to 8192 UTF-8 bytes of nonblank text."),
    "invalid_turns": (2, "--max-turns must be an integer from 1 to 60."),
    "invalid_timeout": (2, "--timeout must be an integer from 1 to 1800."),
    "invalid_budget": (
        2,
        "--budget must be between 0.000001 and 100 USD, with at most six decimal places.",
    ),
    "missing_darkbloom_key": (2, "DARKBLOOM_API_KEY is required."),
    "invalid_key": (2, "an API key contains an invalid character."),
    "unreadable_key_file": (2, "the API key file could not be read."),
    "secret_detected": (
        2,
        "a supplied API key was found in the task, command, or candidate change.",
    ),
    "invalid_jobs": (2, "the jobs file is invalid."),
    "invalid_jobs_count": (2, "--jobs must be an integer from 1 to 16."),
    "batch_apply": (2, "--apply is not supported in batch mode."),
    "unsupported_platform": (2, "this version requires a qualified macOS environment."),
    "git_missing": (2, "Git is required but was not found."),
    "claude_missing": (2, "Claude Code is required but was not found."),
    "claude_version": (2, "this version requires Claude Code 2.1.319."),
    "not_repository": (2, "run bloomcall inside a Git working tree."),
    "dirty_repository": (
        2,
        "the checkout must have no staged, unstaged, or untracked changes.",
    ),
    "unsupported_repository": (2, "this Git repository configuration is not supported."),
    "sandbox_unavailable": (3, "the required sandbox is unavailable; no agent will run."),
    "sandbox_failed": (3, "the sandbox could not enforce the required isolation."),
    "price_unavailable": (3, "Darkbloom model pricing or limits could not be verified."),
    "bridge_failed": (3, "the local Darkbloom bridge could not start."),
    "spend_unavailable": (
        3,
        "the required spending limit cannot be enforced; paid work stopped.",
    ),
    "accounting_error": (
        3,
        "provider accounting exceeded or invalidated its reservation; paid work stopped.",
    ),
    "workspace_failed": (3, "the attempt workspace could not be prepared or inspected."),
    "candidate_invalid": (3, "the candidate contains an unsupported or unsafe path."),
    "agent_launch_failed": (3, "Claude Code could not be started."),
    "test_launch_failed": (3, "the test command could not be started."),
    "storage_failed": (3, "the run record or patch could not be stored safely."),
    "cleanup_failed": (
        3,
        "an attempt workspace could not be removed; inspect the run directory.",
    ),
    "internal_error": (3, "an unexpected internal error stopped the run."),
    "budget_exhausted": (4, "the remaining budget cannot cover the next paid operation."),
    "checkout_changed": (
        5,
        "the checkout changed during the run; the patch was not applied.",
    ),
    "apply_failed": (
        5,
        "the winning patch could not be applied; the saved patch is available.",
    ),
    "cancelled": (130, "cancelled; paid work stopped."),
}


class BloomError(Exception):
    """One approved machine-readable error code; the message equals the code."""

    code: str

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Limits:
    turns: int
    seconds: int
    budget_microusd: int


@dataclass(frozen=True)
class Request:
    task: str
    test: str
    apply: bool
    limits: Limits
    mode: str  # cascade, darkbloom_only, or claude_only (evaluation harness only)


@dataclass(frozen=True)
class Credentials:
    darkbloom: Optional[str] = field(repr=False)
    anthropic: Optional[str] = field(repr=False)


@dataclass(frozen=True)
class Repository:
    root: Path
    base: str


@dataclass(frozen=True)
class Workspace:
    root: Path
    home: Path
    config: Path
    tmp: Path


@dataclass(frozen=True)
class Price:
    model: str
    input_usd_per_token: Decimal
    output_usd_per_token: Decimal
    context_tokens: int
    max_output_tokens: int


@dataclass(frozen=True)
class AgentResult:
    status: str
    exit_code: Optional[int]
    turns: Optional[int]
    elapsed_ms: int
    reported_microusd: Optional[int]


@dataclass(frozen=True)
class TestResult:
    __test__ = False  # not a pytest class

    status: str
    exit_code: Optional[int]
    elapsed_ms: int


@dataclass(frozen=True)
class Candidate:
    patch: bytes
    paths: Tuple[str, ...]
    source_paths: Tuple[str, ...]


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    record: Optional[Dict[str, Any]]
    error: Optional[str]


@dataclass(frozen=True)
class Services:
    inspect_repository: Callable[..., Any]
    create_workspace: Callable[..., Any]
    capture_candidate: Callable[..., Any]
    apply_candidate: Callable[..., Any]
    remove_workspace: Callable[..., Any]
    fetch_price: Callable[..., Any]
    start_bridge: Callable[..., Any]
    run_agent: Callable[..., Any]
    run_test: Callable[..., Any]
    claude_allowance: Callable[..., Any]
    create_run: Callable[..., Any]
    store_record: Callable[..., Any]
    store_patch: Callable[..., Any]
    monotonic: Callable[[], float]
    utcnow: Callable[[], datetime]
    new_run_id: Callable[[], str]


@dataclass(frozen=True)
class RelayServices(Services):
    """Production services: the sixteen above plus the Claude relay starter (spec 0012).

    start_relay(key, spend, deadline, clock) returns a relay handle. The cascade reads it with
    getattr, so the plain Services that tests build still work; a Claude attempt that finds no
    relay is refused by the runner.
    """

    start_relay: Optional[Callable[..., Any]] = None


# ------------------------------------------------------------ cross-process locks (spec 0013)


def state_root_dir() -> str:
    """$HOME/.local/state/bloomcall, where run records, the git directory and locks live."""
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".local", "state", "bloomcall")


def _checked_directory(path: str, create: bool) -> None:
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


def ensure_state_root() -> str:
    """Create the state root when missing and check it; parents above it are not judged."""
    state = state_root_dir()
    parent = os.path.dirname(state)
    for path in (os.path.dirname(parent), parent):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise BloomError("workspace_failed") from None
    _checked_directory(state, True)
    return state


@contextlib.contextmanager
def exclusive_lock(state: str, *parts: str):
    """Hold a blocking exclusive flock on <state>/<parts...>, creating it on demand.

    Directories between the state root and the file are created and lstat-checked; the lock
    file is opened without following a symlink and must be a regular file owned by this user.
    The descriptor is close-on-exec, so no child process keeps the lock.
    """
    path = state
    for part in parts[:-1]:
        path = os.path.join(path, part)
        _checked_directory(path, True)
    path = os.path.join(path, parts[-1])
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        raise BloomError("workspace_failed") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise BloomError("workspace_failed")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            raise BloomError("workspace_failed") from None
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


__all__ = [
    "VERSION", "ERRORS", "BloomError", "Limits", "Request", "Credentials",
    "Repository", "Workspace", "Price", "AgentResult", "TestResult",
    "Candidate", "Outcome", "Services", "RelayServices",
]
