"""Scripted world for the track 4a tests (cascade and run record, spec 0009).

Loaded by path from tests/test_cascade.py and tests/test_records.py. Nothing here
touches git, a subprocess or the network: all 16 Services callables are fakes.
bloomcall.cascade is imported lazily inside World.execute so a missing module
fails the test body, not collection.

Assumed vocabulary (flagged in the track report, not stated in the spec):
  AgentResult.status   completed | agent_error | turn_limit | wall_limit | tool_leak | cancelled
  TestResult.status    passed | failed | timeout | error | cancelled   (spec 4.13)
  arm names            "d" (Darkbloom) and "c" (Claude)               (spec 4.5, 4.3 sandbox)
  claude_allowance(R)  returns (cli_budget_microusd, max_session_charge_microusd)
  Darkbloom cost       reaches the run through the SpendGuard handed to run_agent
                       (spend.reserve("d", n) then spend.settle(n_id, charge))
  Claude cost          reaches the run through the SpendGuard like Darkbloom's, because the Claude
                       relay reserves and settles each request (spec 0012); the cascade reads
                       the relay handle's `calls` rows. AgentResult.reported_microusd is ignored.
"""
import copy
import hashlib
import importlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

D_KEY = "D_TEST_CREDENTIAL_123456789"
C_KEY = "C_TEST_CREDENTIAL_123456789"
RUN_ID = "0123456789abcdef0123456789abcdef"
BASE = "1" * 40
TASK = "Fix empty input."
TEST_CMD = "python3 -m unittest"
MODEL_D = "qwen4-35b-a3b"  # Experiment 3: 8 of 8 against nemotron-super 3 of 8
MODEL_C = "claude-opus-5-5"
BUDGET = 3000000
CLOCK0 = 1000.0
START = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)

D_PATCH = (
    b"diff --git a/src/parser.py b/src/parser.py\n--- a/src/parser.py\n"
    b"+++ b/src/parser.py\n@@ -1 +1 @@\n-old\n+darkbloom-fix\n"
)
C_PATCH = (
    b"diff --git a/src/parser.py b/src/parser.py\n--- a/src/parser.py\n"
    b"+++ b/src/parser.py\n@@ -1 +1 @@\n-old\n+claude-fix\n"
)

TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")

STATES = ["preflight", "ready", "darkbloom", "handoff", "claude", "saving", "applying", "finished"]
ATTEMPT_STATUS = {
    "not_started", "running", "accepted", "cancelled", "accounting_error", "infra_error",
    "budget_limit", "turn_limit", "wall_limit", "tool_leak", "agent_error", "no_source",
    "test_timeout", "tests_failed",
}
TOP = [
    "schema_version", "tool_version", "run_id", "started_at", "finished_at", "elapsed_ms",
    "state", "mode", "base_commit", "task_sha256", "test_sha256", "apply_requested",
    "limits", "price", "darkbloom", "claude", "handoff_reason", "winner", "patch", "cost",
    "result", "error", "exit_code", "cleanup",
]
ATTEMPT = [
    "model", "status", "started_at", "finished_at", "elapsed_ms", "agent_exit", "agent_turns",
    "agent_elapsed_ms", "changed_files", "source_files", "test", "known_microusd",
    "unknown_microusd", "active_microusd", "input_tokens", "output_tokens", "calls",
]
CALL = [
    "reservation", "request", "try", "started_at", "elapsed_ms", "status", "http_status",
    "prompt_bytes", "max_tokens", "input_tokens", "output_tokens", "reserved_microusd",
    "known_microusd", "unknown_microusd",
]
CALL_STATUS = {
    "active", "ok", "http_error", "network_error", "timeout", "invalid_response",
    "tool_leak", "cancelled", "error",
}


def contracts():
    return importlib.import_module("bloomcall.contracts")


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def agent(status="completed", exit_code=0, turns=2, ms=8000, reported=None):
    return contracts().AgentResult(status, exit_code, turns, ms, reported)


def result_test(status="passed", exit_code=0, ms=1000):
    return contracts().TestResult(status, exit_code, ms)


def cand(patch=D_PATCH, paths=("src/parser.py",), source=("src/parser.py",)):
    return contracts().Candidate(patch, tuple(paths), tuple(source))


def norm_notice(message):
    """The cascade may or may not add the 'bloomcall: ' prefix and newline."""
    text = message.rstrip("\n")
    if text.startswith("bloomcall: "):
        text = text[len("bloomcall: "):]
    return text


class Handle:
    url = "http://127.0.0.1:1"
    client_key = "local-bridge-credential"

    def __init__(self, world):
        self.world = world
        self.stopped = 0

    def stop(self):
        self.stopped += 1
        self.world.events.append("bridge_stop")


class RelayHandle:
    """The Claude relay's handle: its rows are scripted by the c script's "calls" key."""
    url = "http://127.0.0.1:2"
    client_key = "local-relay-credential"

    def __init__(self, world, calls):
        self.world = world
        self.stopped = 0
        self.calls = list(calls)

    def stop(self):
        self.stopped += 1


class World:
    def __init__(self, tmp_path, mode="cascade", apply=False, anthropic=True, budget=BUDGET,
                 seconds=1800, turns=60, d=None, c=None, allowance=(1000000, 1000100),
                 price_error=None, allowance_error=None, apply_error=None,
                 store_record_error=None, store_patch_error=None, remove_errors=None):
        k = contracts()
        self.k = k
        self.tmp = Path(tmp_path)
        self.repo_root = self.tmp / "repo"
        self.repo_root.mkdir()
        (self.repo_root / "README.md").write_text("original\n")
        self.run_dir = self.tmp / "runs" / RUN_ID
        self.run_dir.mkdir(parents=True)
        self.repo = k.Repository(root=self.repo_root, base=BASE)
        self.request = k.Request(
            task=TASK, test=TEST_CMD, apply=apply,
            limits=k.Limits(turns, seconds, budget), mode=mode,
        )
        self.credentials = k.Credentials(darkbloom=D_KEY, anthropic=C_KEY if anthropic else None)
        self.script = {
            "d": {"agent": agent(), "candidate": cand(D_PATCH), "test": result_test(), "charge": 140,
                  "reserve": 1000},
            "c": {"agent": agent(), "candidate": cand(C_PATCH), "test": result_test(),
                  "charge": 2000, "reserve": 2000},
        }
        self.script["d"].update(d or {})
        self.script["c"].update(c or {})
        self.allowance = allowance
        self.price_error = price_error
        self.allowance_error = allowance_error
        self.apply_error = apply_error
        self.store_record_error = store_record_error
        self.store_patch_error = store_patch_error
        self.remove_errors = remove_errors or {}
        self.t = CLOCK0
        self.events = []
        self.notes = []
        self.records = []
        self.patches = []
        self.ws = {}
        self.create_calls = []
        self.agent_calls = []
        self.test_calls = []
        self.capture_calls = []
        self.apply_calls = []
        self.allowance_calls = []
        self.price_calls = []
        self.bridge_calls = []
        self.removed = []
        self.handles = []
        self.relay_handles = []
        self.relay_calls = []
        self.record_at_agent = {}
        self.files_at_agent = {}
        self.outcome = None
        self.services = self._services()

    # ---------------------------------------------------------------- clock
    def now(self):
        return self.t

    def utcnow(self):
        return START + timedelta(seconds=self.t - CLOCK0)

    def advance_ms(self, ms):
        self.t += ms / 1000.0

    # ------------------------------------------------------------- scripting
    def _resolve(self, value, *args):
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            return value(self, *args)
        return value

    def arm_of(self, workspace):
        for arm, info in self.ws.items():
            if info["workspace"].root == workspace.root:
                return arm
        raise AssertionError("unknown workspace %r" % (workspace,))

    def fire(self, signum):
        os.kill(os.getpid(), signum)
        time.sleep(0.2)

    # -------------------------------------------------------------- services
    def _services(self):
        k = self.k

        def inspect_repository(cwd):
            self.events.append("inspect")
            return self.repo

        def create_workspace(repo, run_dir, arm):
            self.events.append("create_workspace:" + arm)
            self.create_calls.append((repo, run_dir, arm))
            self._resolve(self.script[arm].get("create_error"), arm)
            root = self.tmp / "ws" / arm / "tree"
            root.mkdir(parents=True)
            ws = k.Workspace(root=root, home=root.parent / "home", config=root.parent / "config",
                             tmp=root.parent / "tmp")
            self.ws[arm] = {"workspace": ws, "files": {}, "base": repo.base, "live": True,
                            "run_dir": run_dir}
            return ws

        def capture_candidate(repo, workspace):
            arm = self.arm_of(workspace)
            self.events.append("capture:" + arm)
            self.capture_calls.append((arm, repo, workspace))
            value = self._resolve(self.script[arm]["candidate"], workspace)
            self.script[arm]["captured"] = value
            return value

        def apply_candidate(repo, candidate):
            self.events.append("apply")
            self.apply_calls.append((repo, candidate))
            if self.apply_error is not None:
                raise self.apply_error
            return None

        def remove_workspace(repo, workspace):
            arm = self.arm_of(workspace)
            self.events.append("remove:" + arm)
            self.removed.append(arm)
            self.ws[arm]["live"] = False
            error = self.remove_errors.get(arm)
            if error is not None:
                raise error

        def fetch_price(model, key, timeout):
            self.events.append("fetch_price")
            self.price_calls.append((model, key, timeout))
            if self.price_error is not None:
                raise self.price_error
            return k.Price(model, Decimal("0.000001"), Decimal("0.000002"), 1000, 100)

        def start_bridge(key, price, spend, deadline, clock):
            self.events.append("start_bridge")
            self.bridge_calls.append(dict(key=key, price=price, spend=spend, deadline=deadline,
                                          clock=clock))
            self._resolve(self.script["d"].get("bridge_error"))
            handle = Handle(self)
            self.handles.append(handle)
            return handle

        def start_relay(key, spend, deadline, clock):
            self.relay_calls.append(dict(key=key, spend=spend, deadline=deadline, clock=clock))
            handle = RelayHandle(self, self.script["c"].get("calls", []))
            self.relay_handles.append(handle)
            return handle

        def run_agent(arm, request, workspace, credentials, bridge, spend, deadline, clock):
            self.events.append("run_agent:" + arm)
            self.agent_calls.append(dict(arm=arm, request=request, workspace=workspace,
                                         credentials=credentials, bridge=bridge, spend=spend,
                                         deadline=deadline, clock=clock, clock_value=clock()))
            self.record_at_agent[arm] = copy.deepcopy(self.records[-1]) if self.records else None
            self.files_at_agent[arm] = dict(self.ws[arm]["files"])
            script = self.script[arm]
            value = script["agent"]
            if arm == "d" and script["charge"] is not False and not isinstance(value, BaseException):
                reservation = spend.reserve("d", script["reserve"])
                spend.settle(reservation, script["charge"])
            if arm == "c" and script["charge"] is not False and not isinstance(value, BaseException):
                # What the relay does for one request: reserve, then settle on the usage it read.
                reservation = spend.reserve("c", script["reserve"])
                try:
                    spend.settle(reservation, script["charge"])
                except k.BloomError:
                    pass  # the relay latches accounting_error; the agent result says so
            result = self._resolve(value, workspace)
            self.advance_ms(result.elapsed_ms)
            return result

        def run_test(command, workspace, deadline, clock):
            arm = self.arm_of(workspace)
            self.events.append("run_test:" + arm)
            self.test_calls.append(dict(arm=arm, command=command, workspace=workspace,
                                        deadline=deadline, clock=clock, clock_value=clock()))
            result = self._resolve(self.script[arm]["test"], workspace)
            self.advance_ms(result.elapsed_ms)
            return result

        def claude_allowance(available):
            self.events.append("allowance")
            self.allowance_calls.append(available)
            if self.allowance_error is not None:
                raise self.allowance_error
            return self.allowance

        def create_run(state_root, run_id):
            self.events.append("create_run")
            return self.run_dir

        def store_record(run_dir, record):
            self.events.append("store_record")
            if self.store_record_error is not None and self.store_record_error(self):
                raise k.BloomError("storage_failed")
            self.records.append(json.loads(json.dumps(record, allow_nan=False, sort_keys=True)))

        def store_patch(run_dir, patch):
            self.events.append("store_patch")
            if self.store_patch_error is not None:
                raise self.store_patch_error
            self.patches.append(patch)

        return k.RelayServices(
            start_relay=start_relay,
            inspect_repository=inspect_repository, create_workspace=create_workspace,
            capture_candidate=capture_candidate, apply_candidate=apply_candidate,
            remove_workspace=remove_workspace, fetch_price=fetch_price, start_bridge=start_bridge,
            run_agent=run_agent, run_test=run_test, claude_allowance=claude_allowance,
            create_run=create_run, store_record=store_record, store_patch=store_patch,
            monotonic=self.now, utcnow=self.utcnow, new_run_id=lambda: RUN_ID,
        )

    # ------------------------------------------------------------------- run
    def notify(self, message):
        self.notes.append(message)
        self.events.append("notify:" + norm_notice(message))

    def execute(self):
        cascade = importlib.import_module("bloomcall.cascade")
        self.outcome = cascade.execute(self.request, self.repo, self.credentials, self.run_dir,
                                       self.services, notify=self.notify)
        return self.outcome

    # --------------------------------------------------------------- helpers
    @property
    def notices(self):
        return [norm_notice(n) for n in self.notes]

    def arms_run(self):
        return [c["arm"] for c in self.agent_calls]

    def tests_run(self):
        return [c["arm"] for c in self.test_calls]

    def record(self):
        assert self.outcome is not None and self.outcome.record is not None
        return self.outcome.record

    def index(self, event):
        return self.events.index(event)

    def all_workspaces_removed(self):
        return all(not info["live"] for info in self.ws.values())

    def repo_listing(self):
        return sorted(p.name for p in self.repo_root.iterdir())


def _check_ts(value):
    assert isinstance(value, str) and TS.match(value), value


def _check_attempt(name, a, final):
    assert sorted(a) == sorted(ATTEMPT), (name, sorted(a))
    assert a["status"] in ATTEMPT_STATUS, a["status"]
    assert sorted(a["test"]) == ["elapsed_ms", "exit_code", "status"]
    assert a["test"]["status"] in {"not_run", "running", "passed", "failed", "timeout", "error",
                                   "cancelled"}
    for key in ("elapsed_ms", "agent_elapsed_ms", "known_microusd", "unknown_microusd",
                "active_microusd"):
        assert isinstance(a[key], int) and not isinstance(a[key], bool) and a[key] >= 0, key
    assert isinstance(a["calls"], list)
    if a["status"] == "not_started":
        assert a["started_at"] is None and a["finished_at"] is None
        assert a["elapsed_ms"] == 0 and a["test"]["status"] == "not_run" and a["calls"] == []
        assert a["known_microusd"] == a["unknown_microusd"] == a["active_microusd"] == 0
    else:
        _check_ts(a["started_at"])
        if final:
            _check_ts(a["finished_at"])
    for row in a["calls"]:
        # Claude's rows are the relay's and carry kind "relay" (spec 0012).
        assert sorted(row) == sorted(CALL + (["kind"] if name == "claude" else [])), sorted(row)
        assert row["status"] in CALL_STATUS
        assert row["started_at"] is None or TS.match(row["started_at"])
    if a["status"] == "accepted":
        assert a["test"]["status"] == "passed" and a["test"]["exit_code"] == 0
    if final:
        assert a["active_microusd"] == 0


def validate_record(rec, request=None, final=True):
    """Spec 4.13, field for field. Intermediate records pass final=False."""
    assert sorted(rec) == sorted(TOP), sorted(set(rec) ^ set(TOP))
    assert rec["schema_version"] == 1 and isinstance(rec["schema_version"], int)
    assert rec["tool_version"] == "0.1.0"
    assert re.match(r"^[0-9a-f]{32}$", rec["run_id"])
    _check_ts(rec["started_at"])
    assert rec["state"] in STATES
    assert rec["mode"] in {"cascade", "darkbloom_only", "claude_only"}
    assert re.match(r"^([0-9a-f]{40}|[0-9a-f]{64})$", rec["base_commit"])
    assert HEX64.match(rec["task_sha256"]) and HEX64.match(rec["test_sha256"])
    assert isinstance(rec["apply_requested"], bool)
    assert sorted(rec["limits"]) == ["budget_microusd", "seconds", "turns"]
    if rec["price"] is not None:
        assert sorted(rec["price"]) == ["context_tokens", "input_usd_per_token", "max_output_tokens",
                                        "model", "output_usd_per_token"]
        for key in ("input_usd_per_token", "output_usd_per_token"):
            assert isinstance(rec["price"][key], str) and re.match(r"^[0-9]+(\.[0-9]+)?$", rec["price"][key])
    assert rec["winner"] in ("darkbloom", "claude", None)
    assert rec["result"] in {"running", "resolved", "unresolved", "budget_exhausted", "error",
                             "apply_failed", "cancelled"}
    assert rec["cleanup"] in {"pending", "complete", "failed"}
    _check_attempt("darkbloom", rec["darkbloom"], final)
    _check_attempt("claude", rec["claude"], final)
    if request is not None:
        assert rec["task_sha256"] == sha(request.task)
        assert rec["test_sha256"] == sha(request.test)
        assert rec["mode"] == request.mode
        assert rec["apply_requested"] == request.apply
        assert rec["limits"] == {"turns": request.limits.turns, "seconds": request.limits.seconds,
                                 "budget_microusd": request.limits.budget_microusd}
    cost = rec["cost"]
    assert sorted(cost) == ["accounted_microusd", "active_microusd", "known_microusd",
                            "unknown_microusd"]
    d, c = rec["darkbloom"], rec["claude"]
    for key in ("known_microusd", "unknown_microusd", "active_microusd"):
        assert cost[key] == d[key] + c[key], key
    assert cost["accounted_microusd"] == (cost["known_microusd"] + cost["unknown_microusd"]
                                          + cost["active_microusd"])
    if rec["patch"] is not None:
        assert sorted(rec["patch"]) == ["applied", "bytes", "path", "sha256"]
        assert rec["patch"]["path"] == "change.patch"
        assert HEX64.match(rec["patch"]["sha256"])
        assert isinstance(rec["patch"]["bytes"], int) and isinstance(rec["patch"]["applied"], bool)
    if rec["handoff_reason"] is not None:
        assert rec["handoff_reason"] == d["status"]
    if final:
        assert rec["state"] == "finished"
        _check_ts(rec["finished_at"])
        assert isinstance(rec["elapsed_ms"], int) and rec["elapsed_ms"] >= 0
        assert isinstance(rec["exit_code"], int) and not isinstance(rec["exit_code"], bool)
        assert rec["result"] != "running"
        assert cost["active_microusd"] == 0
        assert rec["cleanup"] in ("complete", "failed")
        if rec["winner"] is not None:
            assert rec["patch"] is not None and rec["result"] in ("resolved", "apply_failed")
            assert rec[rec["winner"]]["status"] == "accepted"
        else:
            assert rec["patch"] is None
        if rec["result"] == "resolved" and rec["cleanup"] == "complete":
            assert rec["exit_code"] == 0 and rec["error"] is None
        if rec["error"] is not None:
            assert isinstance(rec["error"], str)
    else:
        assert rec["finished_at"] is None
    json.dumps(rec, allow_nan=False)


def all_text(world):
    """Everything the cascade emitted: records, notices, outcome, patches' metadata."""
    parts = [json.dumps(r, sort_keys=True) for r in world.records]
    parts += [str(n) for n in world.notes]
    if world.outcome is not None:
        parts.append(repr(world.outcome))
        if world.outcome.record is not None:
            parts.append(json.dumps(world.outcome.record, sort_keys=True))
    return "\n".join(parts)
