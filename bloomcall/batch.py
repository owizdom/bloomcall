"""Batch mode (spec 0010): many jobs under one total budget, one folder of results."""
import json
import os
import re
import signal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, TextIO

from bloomcall.contracts import BloomError

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RESERVED = ("report.md", "results.jsonl")
_FINISHED = ("passed", "unresolved", "refused", "infra")
RESULTS_NAME = "results.jsonl"
REPORT_NAME = "report.md"
_REFUSED = ("dirty_repository", "not_repository", "unsupported_repository")


class JobsError(BloomError):
    """invalid_jobs with a one-line detail naming the offending line."""

    def __init__(self, detail: str) -> None:
        super().__init__("invalid_jobs")
        self.detail = detail

    def __str__(self) -> str:
        return self.detail


def load_jobs(path: Any, default_repo: Any) -> List[Dict[str, Any]]:
    """Read a JSON-lines jobs file; every job gets exactly id, task, test, repo."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise JobsError("the jobs file could not be read.")
    jobs = []  # type: List[Dict[str, Any]]
    seen = set()  # type: set
    for number, line in enumerate(text.split("\n"), 1):
        if line.strip() == "":
            continue
        where = "line %d" % number
        try:
            data = json.loads(line)
        except ValueError:
            raise JobsError("jobs file, %s: not valid JSON." % where)
        if not isinstance(data, dict):
            raise JobsError("jobs file, %s: not a JSON object." % where)
        for key in ("task", "test"):
            value = data.get(key)
            if not isinstance(value, str) or value.strip() == "":
                raise JobsError("jobs file, %s: %s must be nonblank text." % (where, key))
        repo = data.get("repo")
        if repo is None:
            repo_path = Path(default_repo)
        elif isinstance(repo, str) and repo != "":
            repo_path = Path(repo)
            if not repo_path.is_absolute():
                repo_path = path.parent / repo_path
        else:
            raise JobsError("jobs file, %s: repo must be a path." % where)
        job_id = data.get("id", "job-%d" % number)
        if (not isinstance(job_id, str) or _ID.fullmatch(job_id) is None
                or job_id.casefold() in _RESERVED):
            raise JobsError("jobs file, %s: id must be 1 to 64 letters, digits, - or _, "
                            "and not report.md or results.jsonl." % where)
        if job_id.casefold() in seen:
            raise JobsError("jobs file, %s: duplicate id." % where)
        seen.add(job_id.casefold())
        jobs.append({"id": job_id, "task": data["task"], "test": data["test"],
                     "repo": str(repo_path)})
    if not jobs:
        raise JobsError("the jobs file holds no jobs.")
    return jobs


def _usd(micro: int) -> str:
    return "$%d.%06d" % divmod(micro, 1000000)


def _secs(ms: int) -> str:
    return "%d.%03ds" % divmod(ms, 1000)


def _side(block: Mapping[str, Any]) -> int:
    return (int(block.get("known_microusd") or 0) + int(block.get("unknown_microusd") or 0)
            + int(block.get("active_microusd") or 0))


def _row_for(job_id: str, record: Optional[Mapping[str, Any]], status: str) -> Dict[str, Any]:
    if record is None:
        return {"id": job_id, "status": status, "cost_microusd": 0, "darkbloom_microusd": 0,
                "claude_microusd": 0, "elapsed_ms": 0}
    cost = record.get("cost") or {}
    return {"id": job_id, "status": status,
            "cost_microusd": int(cost.get("accounted_microusd") or 0),
            "darkbloom_microusd": _side(record.get("darkbloom") or {}),
            "claude_microusd": _side(record.get("claude") or {}),
            "elapsed_ms": int(record.get("elapsed_ms") or 0)}


def _classify(record: Mapping[str, Any]) -> str:
    result = record.get("result")
    if record.get("error") and record.get("exit_code") == 3:
        return "infra"
    if result == "resolved":
        return "passed"
    if result == "unresolved":
        return "unresolved"
    return "infra"


def _write_job_dir(out_dir: Path, job_id: str, record: Optional[Mapping[str, Any]]) -> None:
    directory = out_dir / job_id
    directory.mkdir(parents=True, exist_ok=True)
    if record is None:
        return
    body = {k: v for k, v in record.items() if k != "run_dir"}
    (directory / "run.json").write_text(
        json.dumps(body, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    if record.get("patch") and record.get("run_dir"):
        try:
            data = (Path(str(record["run_dir"])) / "change.patch").read_bytes()
        except OSError:
            return
        (directory / "change.patch").write_bytes(data)


def _load_rows(path: Path) -> List[Dict[str, Any]]:
    out = []  # type: List[Dict[str, Any]]
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _append_row(path: Path, row: Mapping[str, Any]) -> None:
    with open(str(path), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _write_report(out_dir: Path, jobs: List[Dict[str, Any]], rows: List[Dict[str, Any]],
                  skipped: List[str], reached: List[str]) -> None:
    by_id = {r["id"]: r for r in rows}
    lines = ["# bloomcall batch report", ""]
    for job in jobs:
        job_id = job["id"]
        row = by_id.get(job_id)
        if row is not None and job_id not in skipped:
            lines.append("- %s: %s; Darkbloom %s; Claude %s; time %s" % (
                job_id, row["status"], _usd(row["darkbloom_microusd"]),
                _usd(row["claude_microusd"]), _secs(row["elapsed_ms"])))
        elif job_id in skipped:
            lines.append("- %s: skipped for budget; Darkbloom %s; Claude %s; time %s" % (
                job_id, _usd(0), _usd(0), _secs(0)))
    lines += ["",
              "Passed: %d" % sum(1 for r in rows if r["status"] == "passed"),
              "Total cost: " + _usd(sum(r["cost_microusd"] for r in rows)),
              "Total time: " + _secs(sum(r["elapsed_ms"] for r in rows)), ""]
    (out_dir / REPORT_NAME).write_text("\n".join(lines), encoding="utf-8")


def run_batch(jobs: List[Dict[str, Any]], out_dir: Any, total_budget_microusd: int,
              per_job_budget_microusd: int, run_job: Callable[..., Any], *,
              stdout: TextIO, stderr: TextIO) -> int:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    results = out / RESULTS_NAME
    results.touch()
    rows = _load_rows(results)
    done = {r["id"] for r in rows if r.get("status") in _FINISHED}
    spent = sum(int(r.get("cost_microusd") or 0) for r in rows)
    skipped = []  # type: List[str]
    code = None  # type: Optional[int]

    def on_sigint(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt()

    previous = None
    try:
        previous = signal.signal(signal.SIGINT, on_sigint)
    except (ValueError, OSError):
        previous = None
    try:
        for job in jobs:
            job_id = job["id"]
            if job_id in done:
                continue
            if per_job_budget_microusd > total_budget_microusd - spent:
                skipped.append(job_id)
                continue
            record = None  # type: Optional[Dict[str, Any]]
            status = "infra"
            error = None  # type: Optional[str]
            try:
                record = run_job(job, per_job_budget_microusd)
            except KeyboardInterrupt:
                code = 130
                break
            except BloomError as exc:
                error = exc.code
                status = "refused" if error in _REFUSED else "infra"
            except Exception:
                status = "infra"
            if record is not None:
                if record.get("result") == "cancelled":
                    code = 130
                    _write_job_dir(out, job_id, record)
                    row = _row_for(job_id, record, "cancelled")
                    _append_row(results, row)
                    rows.append(row)
                    spent += row["cost_microusd"]
                    break
                status = _classify(record)
                error = record.get("error") or (
                    record.get("result") if record.get("result") == "accounting_error" else None)
            if error == "secret_detected":
                code = 2
            elif error == "accounting_error":
                code = 3
            _write_job_dir(out, job_id, record)
            row = _row_for(job_id, record, status)
            _append_row(results, row)
            rows.append(row)
            spent += row["cost_microusd"]
            if code is not None:
                break
    except KeyboardInterrupt:
        code = 130
    finally:
        if previous is not None:
            try:
                signal.signal(signal.SIGINT, previous)
            except (ValueError, OSError):
                pass
    _write_report(out, jobs, rows, skipped, [])
    if code is None:
        code = 4 if skipped else 0
    stdout.write("bloomcall: batch finished; report in %s\n" % (out / REPORT_NAME))
    return code
