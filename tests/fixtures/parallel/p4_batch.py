"""Spec 0013 P4 helper: a parallel batch of slow fake jobs, run as its own process.

argv: ROOT OUT WORK MODE   (MODE is "first" or "rerun")
first: job-1 returns at once; job-2, job-3 and job-4 block until stop(job) is called for them,
then return a cancelled record that spent 700 micro-dollars. WORK/ready appears once job-2, job-3
and job-4 all run. WORK/ran.txt and WORK/stopped.txt list job ids, one per line, as they happen.
rerun: every job returns a resolved record at once.
"""
import io
import os
import sys
import threading

sys.path.insert(0, sys.argv[1])
from bloomcall import batch  # noqa: E402

out, work, mode = sys.argv[2], sys.argv[3], sys.argv[4]
lock = threading.Lock()
events = {}
started = set()


def log(name, text):
    with lock:
        with open(os.path.join(work, name), "a") as fh:
            fh.write(text + "\n")


def side(total):
    return {"status": "x", "known_microusd": total, "unknown_microusd": 0, "active_microusd": 0}


def record(result, spend, error=None, exit_code=0):
    return {"schema_version": 1, "run_id": "0" * 32, "state": "finished", "result": result,
            "error": error, "exit_code": exit_code, "elapsed_ms": 1000, "winner": None,
            "patch": None, "darkbloom": side(spend), "claude": side(0),
            "cost": {"known_microusd": spend, "unknown_microusd": 0, "active_microusd": 0,
                     "accounted_microusd": spend}}


def run_job(job, budget):
    jid = job["id"]
    log("ran.txt", jid)
    if mode == "rerun" or jid == "job-1":
        return record("resolved", 100)
    with lock:
        ev = events.setdefault(jid, threading.Event())
        started.add(jid)
        if started >= {"job-2", "job-3", "job-4"}:
            open(os.path.join(work, "ready"), "w").write("1")
    if not ev.wait(60):
        return record("resolved", 100)  # never stopped: the test will notice
    return record("cancelled", 700, error="cancelled", exit_code=130)


def stop(job):
    log("stopped.txt", job["id"])
    with lock:
        events.setdefault(job["id"], threading.Event()).set()


run_job.stop = stop
jobs = [{"id": "job-%d" % i, "task": "t", "test": "t", "repo": "/r"} for i in (1, 2, 3, 4)]
code = batch.run_batch(jobs, out, 10000000, 3000000, run_job, stdout=io.StringIO(),
                       stderr=io.StringIO(), parallel=3)
sys.exit(code)
