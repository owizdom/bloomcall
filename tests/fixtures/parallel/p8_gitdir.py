"""Spec 0013 P8 helper: call runner._real_git_dir ROUNDS times and print the directory it returns.

argv: ROOT STATE_HOME_UNUSED START_AT ROUNDS [MARKER]   (HOME comes from the environment)
START_AT is an epoch time so several of these processes start together. With MARKER, that file is
created just before the first call.
"""
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from bloomcall import runner  # noqa: E402
from bloomcall.contracts import Workspace  # noqa: E402

start_at, rounds = float(sys.argv[3]), int(sys.argv[4])
try:
    ws = Workspace(root=Path("/nonexistent/tree"), home=Path("/nonexistent/home"),
                   config=Path("/nonexistent/config"), tmp=Path("/nonexistent/tmp"))
    while time.time() < start_at:
        time.sleep(0.002)
    if len(sys.argv) > 5:
        Path(sys.argv[5]).write_text("1")
    result = None
    for _ in range(rounds):
        result = runner._real_git_dir(ws)
except BaseException:
    traceback.print_exc()
    sys.exit(1)
print(result)
