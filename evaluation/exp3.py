"""Experiment 3 harness: tasks cut from commits, runs, plan execution with spend ceilings, CLI.

Contract: docs/bloomcall/EXP3-CONTRACT.md. Standard library only. A key value is never printed,
logged, written to a result row or passed on a command line; keys are read from the files named by
HEARTH_API_KEY_FILE and BLOOMCALL_ANTHROPIC_KEY_FILE.
"""
import argparse
import fnmatch
import hashlib
import io
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

ARMS = ("d", "cascade", "c")
ANTHROPIC_CAP_MICROUSD = 4500000
INFRA_EXIT_CODES = (3, 4)

# ------------------------------------------------------------------------- git


def _git(repo: Any, *args: str, check: bool = True) -> bytes:
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = subprocess.run(["git", "-c", "core.quotepath=off"] + list(args), cwd=str(repo), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (args[0], proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return ("tests" in parts or fnmatch.fnmatch(name, "test_*.py") or fnmatch.fnmatch(name, "*_test.py"))


def _changed_paths(repo: Any, commit: str) -> List[str]:
    raw = _git(repo, "diff-tree", "--root", "--no-commit-id", "-r", "-z", "--no-renames",
               "--name-only", "--diff-filter=ACMRT", commit)
    return [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]


def candidates(repo: Any, since: str) -> List[Dict[str, Any]]:
    """Eligible single-parent commits dated on or after `since`, oldest first."""
    repo = Path(repo)
    day = since[:10]
    raw = _git(repo, "log", "--format=%H %P %cs %ct")
    rows = []
    for line in raw.decode("ascii").splitlines():
        fields = line.split(" ")
        sha, parents, date, stamp = fields[0], fields[1:-2], fields[-2], int(fields[-1])
        rows.append((stamp, sha, [p for p in parents if p], date))
    rows.reverse()  # log is newest first; keep a stable oldest-first order for equal dates
    rows.sort(key=lambda r: r[0])
    out = []
    for _stamp, sha, parents, date in rows:
        if len(parents) != 1 or date < day:
            continue
        paths = _changed_paths(repo, sha)
        tests = [p for p in paths if _is_test_path(p)]
        sources = [p for p in paths if not _is_test_path(p)]
        if not tests or not sources or not any(p.endswith(".py") for p in sources):
            continue
        subject = _git(repo, "log", "-1", "--format=%s", sha)
        if subject.endswith(b"\n"):
            subject = subject[:-1]
        out.append({"commit": sha, "parent": parents[0], "test_paths": tests, "source_paths": sources,
                    "subject_sha256": hashlib.sha256(subject).hexdigest()})
    return out


def _extract(repo: Any, rev: str, dest: Path, paths: Optional[Sequence[str]] = None) -> None:
    """Unpack rev's tree (or only the literal paths) into dest with git archive; reads only."""
    args = ["archive", "--format=tar", rev]
    if paths:
        args += ["--"] + [":(literal)" + p for p in paths]
    data = _git(repo, *args)
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(["tar", "-x", "-C", str(dest), "-f", "-"], input=data,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError("tar failed: " + proc.stderr.decode("utf-8", "replace").strip())


def _local_git(cwd: Path, *args: str) -> str:
    env = dict(os.environ)
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
                "GIT_AUTHOR_NAME": "exp3", "GIT_AUTHOR_EMAIL": "exp3@example.invalid",
                "GIT_COMMITTER_NAME": "exp3", "GIT_COMMITTER_EMAIL": "exp3@example.invalid"})
    proc = subprocess.run(["git"] + list(args), cwd=str(cwd), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (args[0], proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8").strip()


def prepare(repo: Any, candidate: Dict[str, Any], work_dir: Any, test_command_template: str) -> Dict[str, Any]:
    repo = Path(repo).resolve()
    task_id = "%s-%s" % (repo.name, candidate["commit"][:12])
    task_dir = Path(work_dir) / "tasks" / task_id
    dest = task_dir / "repo"
    if dest.exists():
        shutil.rmtree(str(dest))
    _extract(repo, candidate["parent"], dest)
    _extract(repo, candidate["commit"], dest, candidate["test_paths"])
    _local_git(dest, "init", "-q", "-b", "main")
    _local_git(dest, "add", "-A", "-f")
    _local_git(dest, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "task base")
    base = _local_git(dest, "rev-parse", "HEAD")
    quoted = " ".join(shlex.quote(p) for p in candidate["test_paths"])
    return {
        "task_id": task_id, "source_repo": str(repo), "repo_path": str(dest),
        "commit": candidate["commit"], "parent": candidate["parent"], "base": base,
        "test_paths": list(candidate["test_paths"]), "source_paths": list(candidate["source_paths"]),
        "instruction": "Make the failing tests pass: %s. Do not edit the tests."
                       % ", ".join(candidate["test_paths"]),
        "test_command": test_command_template.replace("{tests}", quoted),
    }


def validate(task: Dict[str, Any], run_test: Callable[[str, Any], Tuple[str, Any]]) -> Dict[str, Any]:
    """Run the task's tests on the base (must fail) and on the base plus the commit's sources (must pass)."""
    repo_path = Path(task["repo_path"])
    scratch = Path(tempfile.mkdtemp(prefix="validate-", dir=str(repo_path.parent)))
    try:
        base_dir, ref_dir = scratch / "base", scratch / "reference"
        shutil.copytree(str(repo_path), str(base_dir), symlinks=True)
        shutil.copytree(str(repo_path), str(ref_dir), symlinks=True)
        _extract(task["source_repo"], task["commit"], ref_dir, task["source_paths"])
        base = run_test(task["test_command"], base_dir)[0]
        reference = run_test(task["test_command"], ref_dir)[0]
    finally:
        shutil.rmtree(str(scratch), ignore_errors=True)
    if base != "failed":
        why = "base is not red: its status is %s, expected failed" % base
    elif reference != "passed":
        why = "reference did not pass: the commit's sources gave %s" % reference
    else:
        why = "base failed and the commit's sources pass"
    return {"task_id": task["task_id"], "base": base, "reference": reference,
            "valid": base == "failed" and reference == "passed", "why": why}


# ------------------------------------------------------------------------ runs


def _patch_paths(record: Dict[str, Any]) -> List[str]:
    paths = list(record.get("patch_paths") or [])
    text = record.get("patch_text") or ""
    for m in re.finditer(r"^diff --git a/(.+?) b/(.+)$", text, re.M):
        paths += [m.group(1), m.group(2)]
    return paths


def run_one(task: Dict[str, Any], arm: str, rep: int, phase: str, tool: Callable[..., Dict[str, Any]],
            budget_microusd: int, limits: Any) -> Dict[str, Any]:
    rec = tool(task, arm, budget_microusd, limits)
    d, c = rec.get("darkbloom") or {}, rec.get("claude") or {}
    touched = set(_patch_paths(rec))
    edited = any(p in touched for p in task["test_paths"])
    result = rec.get("result")
    exit_code = rec.get("exit_code")
    winner = rec.get("winner")
    unknown = sum(int(b.get("unknown_microusd") or 0) + int(b.get("active_microusd") or 0) for b in (d, c))
    patch = rec.get("patch")
    source_files = (rec.get(winner) or {}).get("source_files") if winner in ("darkbloom", "claude") else None
    return {
        "id": "%s__%s__%s__%d" % (phase, task["task_id"], arm, rep),
        "phase": phase, "task_id": task["task_id"], "arm": arm, "rep": rep, "result": result,
        "tests_passed": result == "resolved" and not edited,
        "winner": winner, "handoff_reason": rec.get("handoff_reason"),
        "darkbloom_microusd": int(d.get("known_microusd") or 0),
        "claude_microusd": int(c.get("known_microusd") or 0),
        "unknown_microusd": unknown,
        "elapsed_ms": int(rec.get("elapsed_ms") or 0),
        "darkbloom_ms": int(d.get("elapsed_ms") or 0), "claude_ms": int(c.get("elapsed_ms") or 0),
        "patch_sha256": patch.get("sha256") if patch else None,
        "source_files_changed": int(source_files or 0),
        "tests_edited": edited,
        "infra": exit_code in INFRA_EXIT_CODES or result == "cancelled",
        "exit_code": exit_code,
    }


def run_plan(tasks: Sequence[Dict[str, Any]], arms: Sequence[str], reps: int, phase: str,
             seed: int) -> List[Tuple[Dict[str, Any], str, int]]:
    plan = [(t, a, r) for t in tasks for a in arms for r in range(reps)]
    random.Random(seed).shuffle(plan)
    return plan


def _read_rows(path: Any) -> List[Dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text().splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def _spend(row: Dict[str, Any]) -> Tuple[int, int]:
    """(anthropic, darkbloom) microdollars of a row; unknown spend counts against every provider the arm uses."""
    anth = int(row["claude_microusd"])
    dark = int(row["darkbloom_microusd"])
    unknown = int(row["unknown_microusd"])
    if row["arm"] in ("cascade", "c"):
        anth += unknown
    if row["arm"] in ("cascade", "d"):
        dark += unknown
    return anth, dark


def execute_plan(plan: Sequence[Tuple[Dict[str, Any], str, int]], results_path: Any,
                 tool: Callable[..., Dict[str, Any]], ceilings: Dict[str, int],
                 per_run_budget_microusd: int, limits: Any, *, phase: str,
                 prior_spend: Optional[Dict[str, int]] = None, max_infra: Optional[int] = None,
                 progress: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    path = Path(results_path)
    existing = _read_rows(path)
    done = set(r["id"] for r in existing)
    anth = int((prior_spend or {}).get("anthropic_microusd", 0))
    dark = int((prior_spend or {}).get("darkbloom_microusd", 0))
    for r in existing:
        a, d = _spend(r)
        anth += a
        dark += d
    if max_infra is None and phase == "pilot":
        max_infra = 1
    infra = sum(1 for r in existing if r["phase"] == phase and r["infra"])
    ran = skipped = 0
    stopped = None  # type: Optional[str]
    last = {}  # type: Dict[str, Any]

    def capture(task, arm, budget, lim):  # type: ignore
        last["record"] = tool(task, arm, budget, lim)
        return last["record"]

    for task, arm, rep in plan:
        if "%s__%s__%s__%d" % (phase, task["task_id"], arm, rep) in done:
            skipped += 1
            continue
        anth_left = int(ceilings["anthropic_microusd"]) - anth
        dark_left = int(ceilings["darkbloom_microusd"]) - dark
        if anth_left < per_run_budget_microusd:
            stopped = "anthropic_ceiling"
            break
        if arm != "c" and dark_left < per_run_budget_microusd:
            stopped = "darkbloom_ceiling"
            break
        allowance = [per_run_budget_microusd]
        if arm in ("cascade", "c"):
            allowance.append(anth_left)
        if arm in ("cascade", "d"):
            allowance.append(dark_left)
        row = run_one(task, arm, rep, phase, capture, min(allowance), limits)
        with open(str(path), "a") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        ran += 1
        a, d = _spend(row)
        anth += a
        dark += d
        if row["infra"]:
            infra += 1
        if progress is not None:
            progress(row)
        leaked = (last.get("record") or {}).get("error") == "secret_detected"
        if leaked or (max_infra is not None and infra > max_infra):
            stopped = "kill_criterion"
            break
    return {"ran": ran, "skipped_existing": skipped, "stopped": stopped,
            "anthropic_microusd": anth, "darkbloom_microusd": dark}


# ------------------------------------------------------------- real adapters


def _read_key(var: str) -> Optional[str]:
    path = os.environ.get(var, "")
    if not path:
        return None
    with open(path, "rb") as fh:
        text = fh.read().decode("utf-8")
    return text[:-1] if text.endswith("\n") else text


def _usd(microusd: int) -> str:
    micro = max(1, int(microusd))
    return "%d.%06d" % divmod(micro, 1000000)


def _runs_dir(env: Dict[str, str]) -> Path:
    home = env.get("HOME") or os.path.expanduser("~")
    return Path(home) / ".local" / "state" / "bloomcall" / "runs"


def _no_record() -> Dict[str, Any]:
    return {"exit_code": 3, "result": "error", "error": "no_record", "winner": None,
            "handoff_reason": None, "elapsed_ms": 0, "patch": None,
            "patch_text": "", "patch_paths": []}


def _load_record(runs: Path, before: set) -> Dict[str, Any]:
    fresh = [p for p in runs.iterdir() if p.is_dir() and p.name not in before] if runs.is_dir() else []
    for run_dir in sorted(fresh, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            record = json.loads((run_dir / "run.json").read_text())
        except (OSError, ValueError):
            continue
        text, paths = "", []  # type: Tuple[str, List[str]]
        try:
            text = (run_dir / "change.patch").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        for m in re.finditer(r"^diff --git a/(.+?) b/(.+)$", text, re.M):
            for p in (m.group(1), m.group(2)):
                if p not in paths:
                    paths.append(p)
        record["patch_text"] = text
        record["patch_paths"] = paths
        return record
    return _no_record()


def bloomcall_tool(task: Dict[str, Any], arm: str, budget_microusd: int, limits: Any) -> Dict[str, Any]:
    """Run bloomcall on the task's prepared repository and return its stored run record."""
    from bloomcall import cli
    from bloomcall.contracts import Credentials, Limits, Request

    repo_path = Path(task["repo_path"])
    env = dict(os.environ)
    for name in ("ANTHROPIC_API_KEY", "DARKBLOOM_API_KEY"):
        env.pop(name, None)
    runs = _runs_dir(env)
    before = set(p.name for p in runs.iterdir()) if runs.is_dir() else set()
    turns, seconds = int(limits["turns"]), int(limits["seconds"])
    try:
        if arm in ("d", "cascade"):
            if arm == "cascade":
                key = _read_key("BLOOMCALL_ANTHROPIC_KEY_FILE")
                if key:
                    env["ANTHROPIC_API_KEY"] = key
            argv = ["--budget", _usd(budget_microusd), "--timeout", str(seconds), "--max-turns", str(turns),
                    "--test", task["test_command"], task["instruction"]]
            cli.main(argv, cwd=repo_path, env=env, stdout=io.StringIO(), stderr=io.StringIO())
        elif arm == "c":
            from bloomcall import cascade
            key = _read_key("BLOOMCALL_ANTHROPIC_KEY_FILE")
            services = cli.production_services(env)
            repo = services.inspect_repository(repo_path)
            run_dir = services.create_run(runs, services.new_run_id())
            request = Request(task=task["instruction"], test=task["test_command"], apply=False,
                              limits=Limits(turns, seconds, max(1, int(budget_microusd))), mode="claude_only")
            cascade.execute(request, repo, Credentials(darkbloom=None, anthropic=key), run_dir, services)
        else:
            raise ValueError("unknown arm")
    except Exception:
        pass  # a missing record below becomes exit code 3, no_record
    return _load_record(runs, before)


def sandboxed_run_test(command: str, cwd: Any) -> Tuple[str, Optional[int]]:
    """Run command under the tool's test-arm sandbox, 600 second limit; (status, exit code)."""
    from bloomcall import runner
    from bloomcall.contracts import Workspace

    scratch = Path(tempfile.mkdtemp(prefix="exp3-sbx-"))
    try:
        dirs = {}
        for name in ("home", "config", "tmp"):
            dirs[name] = scratch / name
            dirs[name].mkdir(mode=0o700)
        ws = Workspace(root=Path(cwd), home=dirs["home"], config=dirs["config"], tmp=dirs["tmp"])
        result = runner.run_test(command, ws, time.monotonic() + 600, time.monotonic)
        return result.status, result.exit_code
    finally:
        shutil.rmtree(str(scratch), ignore_errors=True)


# ------------------------------------------------------------------------- CLI


def _load_tasks(path: str) -> List[Dict[str, Any]]:
    text = Path(path).read_text()
    try:
        data = json.loads(text)
        return data if isinstance(data, list) else [data]
    except ValueError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def _write_lines(path: str, rows: Iterable[Dict[str, Any]]) -> None:
    with open(path, "w") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")


def _cmd_candidates(a: argparse.Namespace) -> int:
    for c in candidates(Path(a.repo), a.since):
        print(json.dumps(c, sort_keys=True))
    return 0


def _cmd_prepare(a: argparse.Namespace) -> int:
    cands = candidates(Path(a.repo), a.since)
    if a.limit is not None:
        cands = cands[:a.limit]
    tasks = [prepare(Path(a.repo), c, Path(a.work_dir), a.test_command) for c in cands]
    _write_lines(a.out, tasks)
    print("prepared %d tasks into %s" % (len(tasks), a.out))
    return 0


def _cmd_validate(a: argparse.Namespace) -> int:
    results = [validate(t, sandboxed_run_test) for t in _load_tasks(a.tasks)]
    _write_lines(a.out, results)
    for r in results:
        print("%s valid=%s base=%s reference=%s" % (r["task_id"], r["valid"], r["base"], r["reference"]))
    return 0


def _plan_for(a: argparse.Namespace) -> List[Tuple[Dict[str, Any], str, int]]:
    tasks = _load_tasks(a.tasks)
    if getattr(a, "validated", None):
        ok = set(r["task_id"] for r in _read_rows(a.validated) if r.get("valid"))
        tasks = [t for t in tasks if t["task_id"] in ok]
    arms = [x for x in a.arms.split(",") if x]
    for arm in arms:
        if arm not in ARMS:
            raise SystemExit("unknown arm: " + arm)
    return run_plan(tasks, arms, a.reps, a.phase, a.seed)


def _cmd_plan(a: argparse.Namespace) -> int:
    for t, arm, rep in _plan_for(a):
        print("%s__%s__%s__%d" % (a.phase, t["task_id"], arm, rep))
    return 0


def _cmd_run(a: argparse.Namespace) -> int:
    if a.anthropic_ceiling_microusd > ANTHROPIC_CAP_MICROUSD:
        print("refusing: the Anthropic ceiling may not exceed %d microusd" % ANTHROPIC_CAP_MICROUSD,
              file=sys.stderr)
        return 2
    plan = _plan_for(a)
    existing = _read_rows(a.results)
    done = set(r["id"] for r in existing)
    todo = [(t, arm, rep) for t, arm, rep in plan if "%s__%s__%s__%d" % (a.phase, t["task_id"], arm, rep) not in done]
    anth_runs = sum(1 for _t, arm, _r in todo if arm in ("cascade", "c"))
    dark_runs = sum(1 for _t, arm, _r in todo if arm in ("cascade", "d"))
    anth_bill = anth_runs * a.per_run_budget_microusd
    dark_bill = dark_runs * a.per_run_budget_microusd
    spent_a = a.prior_anthropic_microusd
    spent_d = 0
    for r in existing:
        x, y = _spend(r)
        spent_a += x
        spent_d += y
    left_a = a.anthropic_ceiling_microusd - spent_a
    left_d = a.darkbloom_ceiling_microusd - spent_d
    print("%d runs to do (%d already done)" % (len(todo), len(plan) - len(todo)))
    print("projected worst case, Anthropic: %d microusd (%d runs x %d); remaining allowance %d"
          % (anth_bill, anth_runs, a.per_run_budget_microusd, left_a))
    print("projected worst case, Darkbloom: %d microusd (%d runs x %d); remaining allowance %d"
          % (dark_bill, dark_runs, a.per_run_budget_microusd, left_d))
    if (anth_bill > left_a or dark_bill > left_d) and not a.yes:
        print("refusing to start: the projection exceeds the remaining ceiling; pass --yes to run anyway "
              "(the plan still stops at the ceilings)", file=sys.stderr)
        return 2

    def progress(row: Dict[str, Any]) -> None:
        print("%s result=%s darkbloom=%d claude=%d unknown=%d seconds=%.1f" % (
            row["id"], row["result"], row["darkbloom_microusd"], row["claude_microusd"],
            row["unknown_microusd"], row["elapsed_ms"] / 1000.0), flush=True)

    summary = execute_plan(
        todo, a.results, bloomcall_tool,
        {"anthropic_microusd": a.anthropic_ceiling_microusd, "darkbloom_microusd": a.darkbloom_ceiling_microusd},
        a.per_run_budget_microusd, {"turns": a.max_turns, "seconds": a.timeout}, phase=a.phase,
        prior_spend={"anthropic_microusd": a.prior_anthropic_microusd, "darkbloom_microusd": 0},
        max_infra=a.max_infra, progress=progress)
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["stopped"] is None else 1


def _cmd_report(a: argparse.Namespace) -> int:
    from evaluation import report
    rows = _read_rows(a.results)
    Path(a.out).write_text(report.render(report.build(rows)))
    print("wrote " + a.out)
    return 0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evaluation.exp3")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("candidates")
    s.add_argument("--repo", required=True)
    s.add_argument("--since", required=True)
    s.set_defaults(fn=_cmd_candidates)

    s = sub.add_parser("prepare")
    s.add_argument("--repo", required=True)
    s.add_argument("--since", required=True)
    s.add_argument("--work-dir", required=True)
    s.add_argument("--test-command", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--limit", type=int)
    s.set_defaults(fn=_cmd_prepare)

    s = sub.add_parser("validate")
    s.add_argument("--tasks", required=True)
    s.add_argument("--out", required=True)
    s.set_defaults(fn=_cmd_validate)

    for name, fn in (("plan", _cmd_plan), ("run", _cmd_run)):
        s = sub.add_parser(name)
        s.add_argument("--tasks", required=True)
        s.add_argument("--validated")
        s.add_argument("--arms", default="d,cascade,c")
        s.add_argument("--reps", type=int, default=1)
        s.add_argument("--phase", default="pilot")
        s.add_argument("--seed", type=int, default=0)
        if name == "run":
            s.add_argument("--results", required=True)
            s.add_argument("--work-dir")
            s.add_argument("--per-run-budget-microusd", type=int, required=True)
            s.add_argument("--anthropic-ceiling-microusd", type=int, default=ANTHROPIC_CAP_MICROUSD)
            s.add_argument("--darkbloom-ceiling-microusd", type=int, required=True)
            s.add_argument("--prior-anthropic-microusd", type=int, default=0)
            s.add_argument("--max-infra", type=int)
            s.add_argument("--max-turns", type=int, default=60)
            s.add_argument("--timeout", type=int, default=1800)
            s.add_argument("--yes", action="store_true")
        s.set_defaults(fn=fn)

    s = sub.add_parser("report")
    s.add_argument("--results", required=True)
    s.add_argument("--out", required=True)
    s.set_defaults(fn=_cmd_report)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
