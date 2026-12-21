"""Builders for the Experiment 3 harness tests (contract: EXP3-CONTRACT.md).

Loaded by path from tests/test_exp3.py and tests/test_exp3_report.py. Standard library only.
Nothing here imports the evaluation package.
"""
import hashlib
import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("bloomcall_test_gitrepo_exp3", str(HERE.parent / "git" / "gitrepo.py"))
G = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(G)

FIELDS = [
    "id", "phase", "task_id", "arm", "rep", "result", "tests_passed", "winner", "handoff_reason",
    "darkbloom_microusd", "claude_microusd", "unknown_microusd", "elapsed_ms", "darkbloom_ms",
    "claude_ms", "patch_sha256", "source_files_changed", "tests_edited", "infra", "exit_code",
]

SUBJECTS = {
    "A": "SECRETWORD alpha eligible",
    "B": "quuxsubject test only",
    "C": "zorpsubject source only",
    "D": "plinthsubject readme only source",
    "M": "wibblesubject evil merge",
    "F": "frobsubject spaced test path",
    "G": "gizmosubject underscore test suffix",
}

CALC_BASE = "def add(a, b):\n    return a - b\n"
CALC_EARLY = CALC_BASE + "\n\ndef sub(a, b):\n    return a - b\n"
CALC_A = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
CALC_F = CALC_A + "\n\ndef mul(a, b):\n    return a * b\n"


def _dates(stamp):
    return {"GIT_AUTHOR_DATE": stamp + "T12:00:00+00:00", "GIT_COMMITTER_DATE": stamp + "T12:00:00+00:00"}


def build_source_repo(root):
    """A repository with one commit of every kind the eligibility rules distinguish.

    Returns {"root": Path, "A": sha, "early": sha, ...}. Dates are fixed, so 'since' is testable.
    """
    root = Path(root)
    root.mkdir(parents=True)
    G.git(root, "init", "-q", "-b", "main")
    shas = {}

    def commit(key, subject, day, files):
        G.write_files(root, files)
        G.git(root, "add", "-A")
        G.git(root, "commit", "-q", "-m", subject, env=_dates(day))
        shas[key] = G.head(root)

    commit("base", "base commit", "2026-10-01", {
        "src/calc.py": CALC_BASE, "src/other.py": "OTHER = 1\n", "README.md": "# demo\n",
        "tests/test_old.py": "def test_old():\n    assert True\n"})
    commit("early", "early eligible", "2026-10-20", {
        "src/calc.py": CALC_EARLY, "tests/test_early.py": "def test_early():\n    assert True\n"})
    commit("A", SUBJECTS["A"], "2026-11-10", {
        "src/calc.py": CALC_A,
        "tests/test_calc.py": "from src.calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"})
    commit("B", SUBJECTS["B"], "2026-11-11", {"tests/test_other.py": "def test_other():\n    assert True\n"})
    commit("C", SUBJECTS["C"], "2026-11-12", {"src/other.py": "OTHER = 2\n"})
    commit("D", SUBJECTS["D"], "2026-11-13", {
        "README.md": "# demo\n\nmore\n", "tests/test_readme.py": "def test_readme():\n    assert True\n"})
    # an evil merge: two parents, and a diff against the first parent with both a test and a source file
    G.git(root, "checkout", "-q", "-b", "side")
    commit("side", "side test only", "2026-11-14", {"tests/test_side.py": "def test_side():\n    assert True\n"})
    G.git(root, "checkout", "-q", "main")
    G.git(root, "merge", "-q", "--no-ff", "--no-commit", "side", env=_dates("2026-11-14"))
    G.write_files(root, {"src/merged.py": "MERGED = True\n",
                         "tests/test_merged.py": "def test_merged():\n    assert True\n"})
    G.git(root, "add", "-A")
    G.git(root, "commit", "-q", "-m", SUBJECTS["M"], env=_dates("2026-11-14"))
    shas["M"] = G.head(root)
    commit("F", SUBJECTS["F"], "2026-11-20", {
        "src/calc.py": CALC_F,
        "tests/my tests/test_mul.py": "from src.calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"})
    commit("G", SUBJECTS["G"], "2026-11-22", {
        "pkg/util.py": "def util():\n    return 1\n",
        "pkg/util_test.py": "def test_util():\n    assert True\n"})
    shas["root"] = root
    return shas


def patch_text(paths):
    out = []
    for p in paths:
        out.append("diff --git a/%s b/%s\n--- a/%s\n+++ b/%s\n@@ -1 +1 @@\n-old\n+new\n" % (p, p, p, p))
    return "".join(out)


def make_record(result="resolved", winner="darkbloom", reason=None, error=None, exit_code=0,
                elapsed_ms=10000, d_ms=4000, c_ms=0, d_known=0, c_known=0, d_unknown=0, c_unknown=0,
                paths=("src/calc.py",), source_files=None):
    """The record the injected tool returns: the bloomcall run record plus the patch the harness inspects.

    'patch_text' (unified diff) and 'patch_paths' (list) are both supplied; the harness may use either.
    """
    d_status = "not_started" if d_ms == 0 and d_known == 0 and d_unknown == 0 and winner != "darkbloom" else "accepted"
    c_status = "not_started" if c_ms == 0 and c_known == 0 and c_unknown == 0 and winner != "claude" else "accepted"
    nsrc = len(paths) if source_files is None else source_files
    rec = {
        "schema_version": 1, "run_id": "0" * 32, "state": "finished", "mode": "cascade",
        "result": result, "winner": winner, "handoff_reason": reason, "error": error, "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "darkbloom": {"model": "m-d", "status": d_status, "elapsed_ms": d_ms, "known_microusd": d_known,
                      "unknown_microusd": d_unknown, "active_microusd": 0,
                      "changed_files": None, "source_files": nsrc if winner == "darkbloom" else None},
        "claude": {"model": "m-c", "status": c_status, "elapsed_ms": c_ms, "known_microusd": c_known,
                   "unknown_microusd": c_unknown, "active_microusd": 0,
                   "changed_files": None, "source_files": nsrc if winner == "claude" else None},
        "cost": {"known_microusd": d_known + c_known, "unknown_microusd": d_unknown + c_unknown,
                 "active_microusd": 0, "accounted_microusd": d_known + c_known + d_unknown + c_unknown},
        "patch": None, "patch_text": None, "patch_paths": [],
    }
    if winner is not None:
        text = patch_text(paths)
        rec["patch"] = {"path": "change.patch", "sha256": hashlib.sha256(text.encode()).hexdigest(),
                        "bytes": len(text), "applied": False}
        rec["patch_text"] = text
        rec["patch_paths"] = list(paths)
    return rec


class FakeTool:
    """tool(task, arm, budget_microusd, limits) -> record. Records every call."""

    def __init__(self, fn=None):
        self.fn = fn or (lambda task, arm, budget, limits: default_record(arm))
        self.calls = []

    def __call__(self, task, arm, budget, limits):
        self.calls.append((task["task_id"], arm, budget, limits))
        return self.fn(task, arm, budget, limits)


def default_record(arm, cost=100):
    if arm == "d":
        return make_record(winner="darkbloom", d_known=cost, d_ms=1000)
    if arm == "c":
        return make_record(winner="claude", c_known=cost, c_ms=1000, d_ms=0)
    return make_record(winner="claude", reason="tests_failed", d_known=cost, c_known=cost, d_ms=500, c_ms=500)
