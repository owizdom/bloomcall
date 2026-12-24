"""Spec 0013 P7 helper: create and remove CYCLES worktrees of one repository, then exit.

argv: ROOT REPO RUNS START_AT CYCLES   (HOME comes from the environment; START_AT is an epoch time
so that two of these processes start together)
"""
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bloomcall import workspace  # noqa: E402

repo_dir, runs, start_at, cycles = Path(sys.argv[2]), Path(sys.argv[3]), float(sys.argv[4]), int(sys.argv[5])
try:
    repo = workspace.inspect_repository(repo_dir)
    while time.time() < start_at:
        time.sleep(0.005)
    for i in range(cycles):
        run_dir = runs / str(i)
        run_dir.mkdir(parents=True)
        ws = workspace.create_workspace(repo, run_dir, "d")
        (Path(ws.root) / "scratch.txt").write_text("x\n")
        workspace.remove_workspace(repo, ws)
except BaseException:
    traceback.print_exc()
    sys.exit(1)
print("ok")
