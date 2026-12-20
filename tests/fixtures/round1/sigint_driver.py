"""Run bloomcall.cli.main once in its own process for the signal tests.

usage: sigint_driver.py REPO HOME PROVIDER_URL RESULT_JSON
PATH is the caller's (a slow git wrapper first). Only the Darkbloom key is set, so the run is
Darkbloom only. Writes {"code", "out", "err"} to RESULT_JSON when main returns.
"""
import io
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from bloomcall import cli  # noqa: E402

repo, home, url, result = sys.argv[1:5]
env = {"HOME": home, "PATH": os.environ["PATH"], "DARKBLOOM_API_KEY": "sk-dark-ROUND1-SENTINEL-77aa",
       "BLOOMCALL_TEST_DARKBLOOM_URL": url}
out, err = io.StringIO(), io.StringIO()
code = cli.main(["--test", "true", "Fix it."], cwd=Path(repo), env=env, stdout=out, stderr=err)
Path(result).write_text(json.dumps({"code": code, "out": out.getvalue(), "err": err.getvalue()}))
sys.exit(code)
