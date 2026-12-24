"""Spec 0013 P7 helper: one worktree create or remove, reporting progress through marker files.

argv: ROOT REPO RUN_DIR MARKERS MODE   (MODE is "create" or "remove"; HOME from the environment)
create: touch MARKERS/about, create a workspace, touch MARKERS/done.
remove: create a workspace, touch MARKERS/created, wait for MARKERS/go, touch MARKERS/about,
        remove the workspace, touch MARKERS/done.
"""
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bloomcall import workspace  # noqa: E402

repo_dir, run_dir, markers, mode = Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), sys.argv[5]


def touch(name):
    (markers / name).write_text("1")


try:
    repo = workspace.inspect_repository(repo_dir)
    run_dir.mkdir(parents=True)
    if mode == "create":
        touch("about")
        workspace.create_workspace(repo, run_dir, "d")
    else:
        ws = workspace.create_workspace(repo, run_dir, "d")
        touch("created")
        end = time.time() + 30
        while not (markers / "go").exists() and time.time() < end:
            time.sleep(0.01)
        touch("about")
        workspace.remove_workspace(repo, ws)
    touch("done")
except BaseException:
    traceback.print_exc()
    sys.exit(1)
