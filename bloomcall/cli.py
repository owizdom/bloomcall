"""Command line layer: argument parsing, credentials, preflight, result lines."""
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple

from bloomcall.contracts import (
    ERRORS,
    VERSION,
    BloomError,
    Credentials,
    Limits,
    Outcome,
    Repository,
    RelayServices,
    Request,
    Services,
)

HELP = """\
Usage: bloomcall [--apply] [--max-turns N] [--timeout SECONDS] [--budget USD] --test COMMAND TASK

Try Darkbloom first. Hand off to Claude on an agent error, no source change, or failing tests.

Options:
  --test COMMAND     Test command to run in each attempt's workspace.
  --apply            Apply the winning patch to the current checkout.
  --max-turns N      Agent turns per attempt (1-200; default: 60).
  --timeout SECONDS  Wall time per attempt (1-1800; default: 1800).
  --budget USD       Total spending limit (0.000001-100; default: 3.00).
  --help             Show this help.
  --version          Show the installed version.

Environment:
  DARKBLOOM_API_KEY  Required.
  ANTHROPIC_API_KEY  Optional. Without it, run Darkbloom only.

The repository must be clean. Changes are saved as a patch unless --apply is given.
"""

NOTICE_NO_ANTHROPIC = "bloomcall: ANTHROPIC_API_KEY is missing; running Darkbloom only.\n"

# Set by main before it calls execute; the real execute builds notify from it.
_notice_stream = None  # type: Optional[TextIO]

_VALUE_OPTIONS = {"--test": "test", "--max-turns": "turns", "--timeout": "timeout", "--budget": "budget"}
_SWITCHES = {"--apply": "apply"}
_DIGITS = re.compile(r"[0-9]+")
_MONEY = re.compile(r"[0-9]+(?:\.[0-9]{1,6})?")


def _fail(code: str) -> BloomError:
    return BloomError(code)


def _int_option(raw: str, low: int, high: int, code: str) -> int:
    if not _DIGITS.fullmatch(raw):
        raise _fail(code)
    value = int(raw)
    if value < low or value > high:
        raise _fail(code)
    return value


def _budget_microusd(raw: str) -> int:
    if not _MONEY.fullmatch(raw):
        raise _fail("invalid_budget")
    amount = Decimal(raw)
    if amount < Decimal("0.000001") or amount > Decimal(100):
        raise _fail("invalid_budget")
    return int(amount * 1000000)


def _text_ok(text: str, max_bytes: int) -> bool:
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    return 0 < size <= max_bytes and text.strip() != ""


def _scan(argv: Sequence[str]) -> Tuple[Dict[str, str], bool, Optional[str]]:
    """Structural pass: returns (values, apply, task) or raises invalid_arguments."""
    values = {}  # type: Dict[str, str]
    apply_seen = False
    positionals = []  # type: List[str]
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        i += 1
        if tok == "--":
            positionals.extend(argv[i:])
            break
        if tok.startswith("-") and tok != "-":
            name, eq, inline = tok.partition("=")
            if name in _SWITCHES and not eq:
                if apply_seen:
                    raise _fail("invalid_arguments")
                apply_seen = True
            elif name in _VALUE_OPTIONS:
                key = _VALUE_OPTIONS[name]
                if key in values:
                    raise _fail("invalid_arguments")
                if eq:
                    values[key] = inline
                else:
                    if i >= n or argv[i].startswith("--"):
                        raise _fail("invalid_arguments")
                    values[key] = argv[i]
                    i += 1
            else:
                raise _fail("invalid_arguments")
        else:
            positionals.append(tok)
    if "test" not in values or len(positionals) != 1:
        raise _fail("invalid_arguments")
    return values, apply_seen, positionals[0]


def parse_args(argv: Sequence[str]) -> Request:
    """Parse a task invocation. The initial mode is cascade."""
    values, apply_flag, task = _scan(argv)
    assert task is not None
    if not _text_ok(task, 32768):
        raise _fail("invalid_task")
    test = values["test"]
    if not _text_ok(test, 8192):
        raise _fail("invalid_test")
    turns = _int_option(values.get("turns", "60"), 1, 200, "invalid_turns")
    seconds = _int_option(values.get("timeout", "1800"), 1, 1800, "invalid_timeout")
    budget = _budget_microusd(values.get("budget", "3.00"))
    return Request(task=task, test=test, apply=apply_flag,
                   limits=Limits(turns, seconds, budget), mode="cascade")


# ---------------------------------------------------------------- credentials


def _read_key_file(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        raise _fail("unreadable_key_file")
    if text.endswith("\n"):
        text = text[:-1]
    return text


def _credentials(env: Mapping[str, str]) -> Credentials:
    dark = env.get("DARKBLOOM_API_KEY", "")
    if dark == "":
        path = env.get("HEARTH_API_KEY_FILE", "")
        if path != "":
            dark = _read_key_file(path)
    if dark.strip() == "":
        raise _fail("missing_darkbloom_key")
    if "\r" in dark or "\n" in dark:
        raise _fail("invalid_key")
    claude = env.get("ANTHROPIC_API_KEY", "")
    if claude.strip() == "":
        claude_key = None  # type: Optional[str]
    else:
        if "\r" in claude or "\n" in claude:
            raise _fail("invalid_key")
        claude_key = claude
    return Credentials(darkbloom=dark, anthropic=claude_key)


def _check_secrets(request: Request, cred: Credentials) -> None:
    for key in (cred.darkbloom, cred.anthropic):
        if key and (key in request.task or key in request.test):
            raise _fail("secret_detected")


# ------------------------------------------------------------------- services


TEST_URL_VARIABLE = "BLOOMCALL_TEST_DARKBLOOM_URL"
TEST_ANTHROPIC_URL_VARIABLE = "BLOOMCALL_TEST_ANTHROPIC_URL"


def production_services(env: Optional[Mapping[str, str]] = None) -> Services:
    """Wire the real implementations. Modules from later tracks load here, not at import.

    A non-empty BLOOMCALL_TEST_DARKBLOOM_URL in env replaces Darkbloom's base URL and marks the
    run record with test_endpoint true. BLOOMCALL_TEST_ANTHROPIC_URL does the same for the Claude
    relay's upstream. Both are read from env only.
    """
    test_url = (env or {}).get(TEST_URL_VARIABLE) or None
    test_anthropic = (env or {}).get(TEST_ANTHROPIC_URL_VARIABLE) or None
    try:
        import importlib

        def mod(name: str) -> Any:
            return importlib.import_module("bloomcall." + name)

        workspace, bridge, runner = mod("workspace"), mod("bridge"), mod("runner")
        limits, records = mod("limits"), mod("records")
        relay = mod("claude_relay")
        fetch_price, start_bridge, store_record = (
            bridge.fetch_price, bridge.start_bridge, records.store_record)
        if test_url is not None:
            def fetch_price(model, key, timeout, _f=bridge.fetch_price):  # type: ignore
                return _f(model, key, timeout, base_url=test_url)

            def start_bridge(key, price, spend, deadline, clock,  # type: ignore
                             _f=bridge.start_bridge):
                return _f(key, price, spend, deadline, clock, base_url=test_url)

        def start_relay(key, spend, deadline, clock):
            kwargs = {"clock": clock}
            if test_anthropic is not None:
                kwargs["upstream"] = test_anthropic
            return relay.start_claude_relay(key, spend, deadline, **kwargs)

        marked = test_url is not None or test_anthropic is not None

        def store_record(run_dir, record, _f=records.store_record):  # type: ignore
            return _f(run_dir, dict(record, test_endpoint=marked))

        return RelayServices(
            inspect_repository=workspace.inspect_repository,
            create_workspace=workspace.create_workspace,
            capture_candidate=workspace.capture_candidate,
            apply_candidate=workspace.apply_candidate,
            remove_workspace=workspace.remove_workspace,
            fetch_price=fetch_price,
            start_bridge=start_bridge,
            run_agent=runner.run_agent,
            run_test=runner.run_test,
            claude_allowance=limits.claude_allowance,
            create_run=records.create_run,
            store_record=store_record,
            store_patch=records.store_patch,
            monotonic=time.monotonic,
            utcnow=lambda: datetime.now(timezone.utc),
            new_run_id=lambda: secrets.token_hex(16),
            start_relay=start_relay,
        )
    except (ImportError, AttributeError):
        raise BloomError("internal_error")


def execute(request: Request, repo: Repository, credentials: Credentials,
            run_dir: Path, services: Services) -> Outcome:
    """Thin wrapper; the cascade module is imported only when a run starts."""
    import importlib

    cascade = importlib.import_module("bloomcall.cascade")
    stream = _notice_stream

    def notify(message: str) -> None:
        if stream is None:
            return
        line = message if message.startswith("bloomcall: ") else "bloomcall: " + message
        stream.write(line if line.endswith("\n") else line + "\n")
        try:
            stream.flush()
        except Exception:
            pass

    return cascade.execute(request, repo, credentials, run_dir, services, notify=notify)


# --------------------------------------------------------------------- output


def _error_line(code: str) -> Tuple[int, str]:
    if code not in ERRORS:
        code = "internal_error"
    exit_code, text = ERRORS[code]
    return exit_code, "bloomcall: " + text + "\n"


def _usd(micro: int) -> str:
    return "$%d.%06d" % (micro // 1000000, micro % 1000000)


_RESULT_TEXT = {
    "unresolved": "unresolved",
    "budget_exhausted": "budget exhausted",
    "error": "error",
    "apply_failed": "patch not applied",
    "cancelled": "cancelled",
}


def _result_text(record: Mapping[str, Any]) -> str:
    result = record.get("result")
    if result == "resolved":
        return "resolved by Claude" if record.get("winner") == "claude" else "resolved by Darkbloom"
    return _RESULT_TEXT.get(str(result), "error")


def _unknown(block: Mapping[str, Any]) -> int:
    return int(block.get("unknown_microusd") or 0) + int(block.get("active_microusd") or 0)


def _result_lines(record: Mapping[str, Any]) -> str:
    d, c, cost = record["darkbloom"], record["claude"], record["cost"]
    run_dir = "~/.local/state/bloomcall/runs/" + str(record["run_id"])
    out = [
        "Darkbloom: %s; cost %s; unknown up to %s"
        % (d["status"], _usd(int(d["known_microusd"])), _usd(_unknown(d))),
        "Claude: %s; cost %s; unknown up to %s"
        % (c["status"], _usd(int(c["known_microusd"])), _usd(_unknown(c))),
        "Total: %s; unknown up to %s; budget %s"
        % (_usd(int(cost["known_microusd"])), _usd(_unknown(cost)),
           _usd(int(record["limits"]["budget_microusd"]))),
        "Result: " + _result_text(record),
    ]
    patch = record.get("patch")
    if patch:
        out.append("Patch: " + run_dir + "/change.patch")
        if patch.get("applied"):
            out.append("Applied: yes")
    out.append("Record: " + run_dir + "/run.json")
    return "".join(line + "\n" for line in out)


def main(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdout: TextIO,
    stderr: TextIO,
    services: Optional[Services] = None
) -> int:
    """Public CLI seam. Returns the process exit code."""
    global _notice_stream
    try:
        argv = list(argv)
        if argv == ["--help"]:
            stdout.write(HELP)
            return 0
        if argv == ["--version"]:
            stdout.write("bloomcall " + VERSION + "\n")
            return 0
        if argv and argv[0] == "batch":
            return _batch(argv[1:], cwd, env, stdout, stderr, services)
        request = parse_args(argv)
        creds = _credentials(env)
        _check_secrets(request, creds)
        if creds.anthropic is None:
            request = Request(request.task, request.test, request.apply,
                              request.limits, "darkbloom_only")
            stderr.write(NOTICE_NO_ANTHROPIC)
        if services is None:
            services = production_services(env)
        repo = services.inspect_repository(cwd)
        home = env.get("HOME") or os.path.expanduser("~")
        state_root = Path(home) / ".local" / "state" / "bloomcall" / "runs"
        run_dir = services.create_run(state_root, services.new_run_id())
        _notice_stream = stderr
        outcome = execute(request, repo, creds, run_dir, services)
        return _report(outcome, stdout, stderr)
    except BloomError as exc:
        exit_code, line = _error_line(exc.code)
        detail = getattr(exc, "detail", None)
        if detail:
            line = "bloomcall: " + detail + "\n"
        stderr.write(line)
        return exit_code
    except Exception:
        stderr.write(_error_line("internal_error")[1])
        return 3


_BATCH_OPTIONS = {"--budget": "budget", "--per-job-budget": "per", "--out": "out", "--jobs": "jobs"}


def _parse_batch(argv: Sequence[str]) -> Tuple[str, Dict[str, str]]:
    values = {}  # type: Dict[str, str]
    positionals = []  # type: List[str]
    apply_seen = False
    i, n = 0, len(argv)
    while i < n:
        tok = argv[i]
        i += 1
        if tok == "--":
            positionals.extend(argv[i:])
            break
        if tok.startswith("-") and tok != "-":
            name, eq, inline = tok.partition("=")
            if name == "--apply":
                apply_seen = True
            elif name in _BATCH_OPTIONS:
                key = _BATCH_OPTIONS[name]
                if key in values:
                    raise _fail("invalid_arguments")
                if eq:
                    values[key] = inline
                elif i >= n or argv[i].startswith("--"):
                    raise _fail("invalid_arguments")
                else:
                    values[key] = argv[i]
                    i += 1
            else:
                raise _fail("invalid_arguments")
        else:
            positionals.append(tok)
    if apply_seen:
        raise _fail("batch_apply")
    if len(positionals) != 1:
        raise _fail("invalid_arguments")
    return positionals[0], values


def _batch(argv: Sequence[str], cwd: Path, env: Mapping[str, str], stdout: TextIO,
           stderr: TextIO, services: Optional[Services]) -> int:
    import importlib

    jobs_arg, values = _parse_batch(argv)
    parallel = _int_option(values.get("jobs", "1"), 1, 16, "invalid_jobs_count")
    total = _budget_microusd(values.get("budget", "10.00"))
    per_job = _budget_microusd(values.get("per", "3.00"))
    cwd = Path(cwd)
    jobs_path = Path(jobs_arg)
    if not jobs_path.is_absolute():
        jobs_path = cwd / jobs_path
    batch = importlib.import_module("bloomcall.batch")
    jobs = batch.load_jobs(jobs_path, cwd)
    creds = _credentials(env)
    if "out" in values:
        out_dir = Path(values["out"])
        if not out_dir.is_absolute():
            out_dir = cwd / out_dir
    else:
        out_dir = cwd / ("bloomcall-batch-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    keys = [k for k in (creds.darkbloom, creds.anthropic) if k]
    texts = [str(out_dir), values.get("out", "")]
    for job in jobs:
        texts.append(job["id"])
    if any(k in t for k in keys for t in texts):
        raise _fail("secret_detected")
    if services is None:
        services = production_services(env)
    mode = "cascade"
    if creds.anthropic is None:
        mode = "darkbloom_only"
        stderr.write(NOTICE_NO_ANTHROPIC)
    svc = services

    def run_job(job: Mapping[str, Any], budget_microusd: int) -> Dict[str, Any]:
        global _notice_stream
        task, test = job["task"], job["test"]
        if not _text_ok(task, 32768):
            raise _fail("invalid_task")
        if not _text_ok(test, 8192):
            raise _fail("invalid_test")
        request = Request(task, test, False, Limits(60, 1800, budget_microusd), mode)
        _check_secrets(request, creds)
        repo = svc.inspect_repository(Path(job["repo"]))
        home = env.get("HOME") or os.path.expanduser("~")
        state_root = Path(home) / ".local" / "state" / "bloomcall" / "runs"
        run_dir = svc.create_run(state_root, svc.new_run_id())
        _notice_stream = stderr
        outcome = execute(request, repo, creds, run_dir, svc)
        if outcome.record is None:
            raise BloomError(outcome.error or "internal_error")
        return dict(outcome.record, run_dir=str(run_dir))

    if parallel == 1:
        return batch.run_batch(jobs, out_dir, total, per_job, run_job, stdout=stdout, stderr=stderr)

    def check_job(job: Mapping[str, Any], budget_microusd: int) -> Request:
        task, test = job["task"], job["test"]
        if not _text_ok(task, 32768):
            raise _fail("invalid_task")
        if not _text_ok(test, 8192):
            raise _fail("invalid_test")
        request = Request(task, test, False, Limits(60, 1800, budget_microusd), mode)
        _check_secrets(request, creds)
        return request

    child_env = dict(env)
    key_file = child_env.get("HEARTH_API_KEY_FILE")
    if key_file and not os.path.isabs(key_file):
        child_env["HEARTH_API_KEY_FILE"] = os.path.join(str(cwd), key_file)
    child_run_job = _ChildRunner(child_env, mode, check_job)
    return batch.run_batch(jobs, out_dir, total, per_job, child_run_job, stdout=stdout,
                           stderr=stderr, parallel=parallel)


_BOOTSTRAP = ("import sys; sys.path.insert(0, %r); "
              "from bloomcall.cli import entrypoint; entrypoint()")


def batch_module() -> Any:
    import importlib
    return importlib.import_module("bloomcall.batch")


def _money(microusd: int) -> str:
    return "%d.%06d" % divmod(int(microusd), 1000000)


class _ChildRunner(object):
    """run_job for parallel batches: each job is a child process running the single-run CLI.

    The child leads its own process group, so the batch forwards signals itself (RULINGS 83, 85).
    """

    def __init__(self, env: Mapping[str, str], mode: str, check: Any) -> None:
        self._env = dict(env)
        self._mode = mode
        self._check = check
        self._lock = threading.Lock()
        self._procs = {}  # type: Dict[str, Any]
        self._stopped = set()  # type: set

    def stop(self, job: Mapping[str, Any]) -> None:
        with self._lock:
            self._stopped.add(job["id"])
            proc = self._procs.get(job["id"])
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGINT)
                except OSError:
                    pass

    def __call__(self, job: Mapping[str, Any], budget_microusd: int) -> Dict[str, Any]:
        job_id = job["id"]
        self._check(job, budget_microusd)
        repo_dir = job["repo"]
        if not Path(repo_dir).is_dir():
            raise _fail("not_repository")
        package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        argv = [sys.executable, "-I", "-c", _BOOTSTRAP % package_dir,
                "--budget", _money(budget_microusd), "--test=" + job["test"], "--", job["task"]]
        with self._lock:
            if job_id in self._stopped:
                raise batch_module().NotStarted()
            try:
                proc = subprocess.Popen(
                    argv, cwd=repo_dir, env=self._env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            except OSError:
                raise _fail("internal_error") from None
            self._procs[job_id] = proc
        try:
            out, _err = proc.communicate()
        finally:
            with self._lock:
                self._procs.pop(job_id, None)
        with self._lock:
            was_stopped = job_id in self._stopped
        loaded = self._load_record(out)
        if loaded is not None:
            return loaded
        if proc.returncode == 2 and not was_stopped:
            raise _fail("dirty_repository")  # refused before any run or request (RULINGS 88)
        return self._unreadable(budget_microusd, was_stopped)

    def _load_record(self, out: bytes) -> Optional[Dict[str, Any]]:
        line = None
        for text in out.decode("utf-8", "replace").splitlines():
            if text.startswith("Record: "):
                line = text[len("Record: "):].strip()
        if not line:
            return None
        home = self._env.get("HOME") or os.path.expanduser("~")
        if line == "~" or line.startswith("~/"):
            line = home + line[1:]
        runs = os.path.realpath(os.path.join(home, ".local", "state", "bloomcall", "runs"))
        path = os.path.realpath(line)
        if os.path.basename(path) != "run.json" or not path.startswith(runs + os.sep):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                record = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict):
            return None
        return dict(record, run_dir=os.path.dirname(path))

    def _unreadable(self, budget_microusd: int, was_stopped: bool) -> Dict[str, Any]:
        """RULINGS 84: no readable Record line, so the whole per-job budget counts as spent."""
        block = {"status": "unknown", "known_microusd": 0,
                 "unknown_microusd": budget_microusd if self._mode == "darkbloom_only" else 0,
                 "active_microusd": 0}
        other = {"status": "unknown", "known_microusd": 0, "unknown_microusd": 0,
                 "active_microusd": 0}
        return {
            "schema_version": 1, "run_id": None, "state": "finished",
            "result": "cancelled" if was_stopped else "error",
            "error": "cancelled" if was_stopped else "internal_error",
            "exit_code": 130 if was_stopped else 3, "elapsed_ms": 0, "winner": None,
            "patch": None, "darkbloom": block, "claude": other,
            "cost": {"known_microusd": 0, "unknown_microusd": budget_microusd,
                     "active_microusd": 0, "accounted_microusd": budget_microusd},
        }


def _report(outcome: Outcome, stdout: TextIO, stderr: TextIO) -> int:
    if outcome.record is not None:
        stdout.write(_result_lines(outcome.record))
    if outcome.error:
        stderr.write(_error_line(outcome.error)[1])
    return outcome.exit_code


def entrypoint() -> None:
    sys.exit(main(sys.argv[1:], cwd=Path.cwd(), env=os.environ,
                  stdout=sys.stdout, stderr=sys.stderr))
