"""Track 4a tests: the cascade (spec 0009, draft 1 sections 4.6, 4.8, 4.9, 4.11, 4.14; AT7-AT16,
AT21, AT22, AT28, AT29 and the Ctrl-C part of AT31).

Every test drives bloomcall.cascade.execute with scripted fake Services (tests/fixtures/cascade/
harness.py). bloomcall is imported lazily so each test fails on its own while the module is missing.
"""
import importlib.util
import json
import signal
from pathlib import Path

import pytest

_PATH = Path(__file__).parent / "fixtures" / "cascade" / "harness.py"
_spec = importlib.util.spec_from_file_location("bloomcall_test_cascade_harness", str(_PATH))
H = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(H)

def err(code):
    import importlib

    return importlib.import_module("bloomcall.contracts").BloomError(code)


def run(tmp_path, **kw):
    w = H.World(tmp_path, **kw)
    w.execute()
    return w


# ------------------------------------------------------------------ red table

NO_SOURCE_CAND = lambda: H.cand(b"diff --git a/README.md b/README.md\n", ("README.md", "tests/test_parser.py", "config.toml"), ())

RED = [
    # id, Darkbloom script overrides, notice reason, does the user's test run on the Darkbloom arm
    ("agent_error", lambda: {"agent": H.agent("agent_error", 1, None, 3000)}, "agent error", False),
    ("turn_limit", lambda: {"agent": H.agent("turn_limit", 0, 60, 20000)}, "turn limit reached", False),
    ("wall_limit", lambda: {"agent": H.agent("wall_limit", -15, 5, 1800000)}, "attempt timed out", False),
    ("tool_leak", lambda: {"agent": H.agent("tool_leak", 0, 3, 5000)}, "tool-call markup detected", False),
    ("no_source", lambda: {"candidate": NO_SOURCE_CAND()}, "no source change", False),
    ("tests_failed", lambda: {"test": H.result_test("failed", 1, 1000)}, "tests failed", True),
    ("test_timeout", lambda: {"test": H.result_test("timeout", None, 5000)}, "tests timed out", True),
]
RED_IDS = [r[0] for r in RED]


def red_world(tmp_path, rid, **kw):
    row = [r for r in RED if r[0] == rid][0]
    d = row[1]()
    return H.World(tmp_path, d=d, **kw), row[2], row[3]


# ----------------------------------------------------------------------- green


def test_green_darkbloom_never_starts_claude(tmp_path):
    w = run(tmp_path)
    assert w.arms_run() == ["d"]
    assert w.tests_run() == ["d"]
    assert [c[2] for c in w.create_calls] == ["d"]
    assert w.allowance_calls == []
    assert w.outcome.exit_code == 0 and w.outcome.error is None
    rec = w.record()
    assert rec["winner"] == "darkbloom" and rec["result"] == "resolved"
    assert rec["darkbloom"]["status"] == "accepted"
    assert rec["claude"]["status"] == "not_started"
    assert rec["handoff_reason"] is None
    assert rec["error"] is None and rec["exit_code"] == 0


def test_green_costs_140_and_saves_the_patch(tmp_path):
    w = run(tmp_path)
    rec = w.record()
    assert rec["cost"] == {"known_microusd": 140, "unknown_microusd": 0, "active_microusd": 0,
                           "accounted_microusd": 140}
    assert rec["darkbloom"]["known_microusd"] == 140
    assert w.patches == [H.D_PATCH]
    assert rec["patch"] == {"path": "change.patch", "sha256": __import__("hashlib").sha256(H.D_PATCH).hexdigest(),
                            "bytes": len(H.D_PATCH), "applied": False}


def test_green_notices_only_starting_darkbloom(tmp_path):
    w = run(tmp_path)
    assert w.notices == ["starting Darkbloom."]


def test_green_attempt_fields(tmp_path):
    w = run(tmp_path)
    d = w.record()["darkbloom"]
    assert d["model"] == H.MODEL_D
    assert d["agent_exit"] == 0 and d["agent_turns"] == 2 and d["agent_elapsed_ms"] == 8000
    assert d["changed_files"] == 1 and d["source_files"] == 1
    assert d["test"] == {"status": "passed", "exit_code": 0, "elapsed_ms": 1000}
    assert d["elapsed_ms"] == 9000
    assert d["started_at"] == "2026-11-10T12:00:00.000Z"
    assert d["finished_at"] == "2026-11-10T12:00:09.000Z"
    assert w.record()["claude"]["model"] == H.MODEL_C


def test_price_fetched_once_with_key_and_recorded_as_decimal_strings(tmp_path):
    w = run(tmp_path)
    assert len(w.price_calls) == 1
    model, key, timeout = w.price_calls[0]
    assert model == H.MODEL_D and key == H.D_KEY and timeout > 0
    assert w.record()["price"] == {
        "model": H.MODEL_D, "input_usd_per_token": "0.000001", "output_usd_per_token": "0.000002",
        "context_tokens": 1000, "max_output_tokens": 100,
    }


def test_bridge_gets_key_price_spend_and_deadline_and_is_stopped(tmp_path):
    w = run(tmp_path)
    assert len(w.bridge_calls) == 1
    call = w.bridge_calls[0]
    assert call["key"] == H.D_KEY
    assert call["price"].model == H.MODEL_D
    assert call["deadline"] == H.CLOCK0 + 1800
    assert w.handles[0].stopped == 1
    d_call = w.agent_calls[0]
    assert d_call["bridge"] is w.handles[0]
    assert d_call["spend"] is call["spend"]
    assert d_call["deadline"] == H.CLOCK0 + 1800
    assert d_call["credentials"] == w.credentials
    assert d_call["request"].task == H.TASK and d_call["request"].test == H.TEST_CMD


def test_judge_runs_the_users_command_in_the_attempt_workspace(tmp_path):
    w = run(tmp_path)
    assert len(w.test_calls) == 1
    call = w.test_calls[0]
    assert call["command"] == H.TEST_CMD
    assert call["workspace"].root == w.ws["d"]["workspace"].root
    assert call["deadline"] == H.CLOCK0 + 1800


def test_tests_and_agent_never_receive_a_key(tmp_path):
    w = run(tmp_path, d={"test": H.result_test("failed", 1, 1000)})
    for call in w.test_calls:
        text = repr((call["command"], call["workspace"], call["deadline"]))
        assert H.D_KEY not in text and H.C_KEY not in text
    # Claude's handle is its own relay, never the Darkbloom bridge (spec 0012).
    assert w.agent_calls[1]["bridge"] is w.relay_handles[0]
    assert w.agent_calls[1]["bridge"] is not w.agent_calls[0]["bridge"]


# ------------------------------------------------------------------- handoffs


@pytest.mark.parametrize("rid", RED_IDS)
def test_red_condition_starts_claude_exactly_once_with_matching_reason(tmp_path, rid):
    w, reason, _ = red_world(tmp_path, rid)
    w.execute()
    assert w.arms_run() == ["d", "c"]
    assert len(w.allowance_calls) == 1
    rec = w.record()
    assert rec["darkbloom"]["status"] == rid
    assert rec["handoff_reason"] == rid
    assert rec["claude"]["status"] == "accepted"
    assert rec["winner"] == "claude" and rec["result"] == "resolved"
    assert w.outcome.exit_code == 0 and w.outcome.error is None
    assert w.notices == ["starting Darkbloom.", "handing off to Claude: %s." % reason]


@pytest.mark.parametrize("rid", RED_IDS)
def test_red_condition_judge_runs_only_when_the_agent_finished_with_source(tmp_path, rid):
    w, _, darkbloom_tested = red_world(tmp_path, rid)
    w.execute()
    expected = ["d", "c"] if darkbloom_tested else ["c"]
    assert w.tests_run() == expected


@pytest.mark.parametrize("rid", RED_IDS)
def test_handoff_is_announced_after_allowance_and_before_claude_starts(tmp_path, rid):
    w, reason, _ = red_world(tmp_path, rid)
    w.execute()
    note = "notify:handing off to Claude: %s." % reason
    assert w.index("allowance") < w.index(note) < w.index("create_workspace:c") < w.index("run_agent:c")
    assert w.index("notify:starting Darkbloom.") < w.index("run_agent:d")


@pytest.mark.parametrize("rid", RED_IDS)
def test_handoff_pays_for_both_sides_and_saves_only_claudes_patch(tmp_path, rid):
    w, _, _ = red_world(tmp_path, rid)
    w.execute()
    rec = w.record()
    assert rec["darkbloom"]["known_microusd"] == 140
    assert rec["claude"]["known_microusd"] == 2000
    assert rec["cost"]["known_microusd"] == 2140
    assert rec["cost"]["accounted_microusd"] == 2140
    assert w.patches == [H.C_PATCH]
    assert rec["patch"]["sha256"] == __import__("hashlib").sha256(H.C_PATCH).hexdigest()


def test_no_source_counts_changed_and_source_files_and_skips_the_judge(tmp_path):
    w, _, _ = red_world(tmp_path, "no_source")
    w.execute()
    d = w.record()["darkbloom"]
    assert d["changed_files"] == 3 and d["source_files"] == 0
    assert d["test"] == {"status": "not_run", "exit_code": None, "elapsed_ms": 0}


@pytest.mark.parametrize("rid,expected", [
    ("tests_failed", {"status": "failed", "exit_code": 1, "elapsed_ms": 1000}),
    ("test_timeout", {"status": "timeout", "exit_code": None, "elapsed_ms": 5000}),
])
def test_darkbloom_test_object_records_failure_and_timeout(tmp_path, rid, expected):
    w, _, _ = red_world(tmp_path, rid)
    w.execute()
    assert w.record()["darkbloom"]["test"] == expected


def test_agent_error_ignores_exit_code_zero_and_never_accepts_the_patch(tmp_path):
    w, _, _ = red_world(tmp_path, "agent_error")
    w.execute()
    assert H.D_PATCH not in w.patches
    assert w.record()["darkbloom"]["agent_exit"] == 1


def test_claude_allowance_is_asked_with_the_remaining_budget(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    assert w.allowance_calls == [H.BUDGET - 140]


def test_unknown_darkbloom_charge_reduces_the_claude_allowance(tmp_path):
    w = H.World(tmp_path, d={"charge": None, "reserve": 5000, "test": H.result_test("failed", 1, 1000)})
    w.execute()
    assert w.allowance_calls == [H.BUDGET - 5000]
    d = w.record()["darkbloom"]
    assert d["known_microusd"] == 0 and d["unknown_microusd"] == 5000
    assert w.record()["cost"]["accounted_microusd"] == 5000 + 2000


def test_claude_without_a_trusted_cost_keeps_its_reservation_as_unknown(tmp_path):
    # Spec 0012: a relay request whose usage could not be read settles as unknown spend.
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, c={"charge": None})
    w.execute()
    c = w.record()["claude"]
    assert c["known_microusd"] == 0 and c["unknown_microusd"] == 2000


RELAY_ROW = {
    "kind": "relay", "reservation": 2, "request": 1, "try": 1, "started_at": "2026-11-10T12:00:00.000Z",
    "elapsed_ms": 900, "status": "ok", "http_status": 200, "prompt_bytes": 1200, "max_tokens": 1000,
    "input_tokens": 500, "output_tokens": 40, "reserved_microusd": 2400, "known_microusd": 2000,
    "unknown_microusd": 0,
}


def test_claude_relay_rows_in_the_record_and_no_session_row(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, c={"calls": [RELAY_ROW]})
    w.execute()
    c = w.record()["claude"]
    assert c["calls"] == [RELAY_ROW]
    assert not any(row["status"] == "session" for row in c["calls"])
    assert c["model"] == H.MODEL_C and c["known_microusd"] == 2000 and c["unknown_microusd"] == 0
    assert w.relay_calls[0]["key"] == H.C_KEY  # only the relay is given the real key


def test_claude_is_reserved_per_request_not_per_session(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    assert w.allowance_calls == [H.BUDGET - 140]
    guard = w.agent_calls[1]["spend"]
    assert guard.totals("c") == (2000, 0)  # the one request the scripted relay settled


# ---------------------------------------------------- Claude's fresh attempt


def test_claude_attempt_uses_a_fresh_workspace_at_the_original_base(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    assert [c[2] for c in w.create_calls] == ["d", "c"]
    assert all(c[0].base == H.BASE for c in w.create_calls)
    assert all(c[1] == w.run_dir for c in w.create_calls)
    assert w.ws["d"]["base"] == w.ws["c"]["base"] == H.BASE
    assert w.ws["d"]["workspace"].root != w.ws["c"]["workspace"].root
    assert [c["workspace"].root for c in w.test_calls] == [w.ws["d"]["workspace"].root,
                                                           w.ws["c"]["workspace"].root]


def test_darkbloom_leftovers_never_reach_claudes_workspace(tmp_path):
    def writes_then_fails(world, ws):
        world.ws["d"]["files"]["d-only.txt"] = "left behind"
        return H.agent("agent_error", 1, None, 2000)

    w = H.World(tmp_path, d={"agent": writes_then_fails})
    before = w.repo_listing()
    w.execute()
    assert w.files_at_agent["d"] == {}
    assert w.ws["d"]["files"] == {"d-only.txt": "left behind"}
    assert w.ws["c"]["files"] == {} and w.files_at_agent["c"] == {}
    assert w.ws["c"]["base"] == H.BASE
    assert w.repo_listing() == before == ["README.md"]
    assert (w.repo_root / "README.md").read_text() == "original\n"


MARKER = "ZZ-DISTINCTIVE-MARKER-4471"


def test_claude_attempt_receives_nothing_from_the_darkbloom_attempt(tmp_path):
    marker_patch = ("diff --git a/src/%s.py b/src/%s.py\n+%s\n" % (MARKER, MARKER, MARKER)).encode()
    w = H.World(tmp_path, d={"candidate": H.cand(marker_patch, ("src/%s.py" % MARKER,), ("src/%s.py" % MARKER,)),
                             "test": H.result_test("failed", 1, 1000)})
    w.execute()
    c_call = [c for c in w.agent_calls if c["arm"] == "c"][0]
    d_call = [c for c in w.agent_calls if c["arm"] == "d"][0]
    assert c_call["request"].task == d_call["request"].task == H.TASK
    assert c_call["request"].test == d_call["request"].test == H.TEST_CMD
    assert c_call["request"].limits == d_call["request"].limits
    assert c_call["bridge"] is w.relay_handles[0] and d_call["bridge"] is not None
    assert c_call["bridge"] is not d_call["bridge"]
    assert c_call["credentials"] == w.credentials
    c_side = repr([c_call["request"], c_call["workspace"], c_call["credentials"], c_call["bridge"]])
    c_side += repr([t for t in w.test_calls if t["arm"] == "c"])
    c_side += repr([x for x in w.capture_calls if x[0] == "c"])
    c_side += repr([x for x in w.create_calls if x[2] == "c"])
    assert MARKER not in c_side
    assert MARKER not in repr(w.allowance_calls)


def test_each_attempt_gets_its_own_deadline_from_its_own_start(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    d_call, c_call = w.agent_calls
    assert d_call["deadline"] == H.CLOCK0 + 1800
    assert d_call["clock_value"] == H.CLOCK0
    assert c_call["clock_value"] == H.CLOCK0 + 9
    assert c_call["deadline"] == H.CLOCK0 + 9 + 1800
    assert [t["deadline"] for t in w.test_calls] == [d_call["deadline"], c_call["deadline"]]


def test_custom_attempt_timeout_is_used_for_both_attempts(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed", seconds=120)
    w.execute()
    assert w.agent_calls[0]["deadline"] == H.CLOCK0 + 120
    assert w.agent_calls[1]["deadline"] == H.CLOCK0 + 9 + 120


def test_the_clock_handed_to_the_agent_is_the_services_clock(tmp_path):
    w = run(tmp_path)
    assert w.agent_calls[0]["clock"]() == w.now()


# -------------------------------------------------------------- both red


def test_both_sides_red_exit_1_with_both_costs_counted(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 127, 1000)},
                c={"test": H.result_test("failed", 127, 1000)})
    w.execute()
    rec = w.record()
    assert w.outcome.exit_code == 1 and w.outcome.error is None
    assert rec["darkbloom"]["status"] == "tests_failed" and rec["claude"]["status"] == "tests_failed"
    assert rec["darkbloom"]["test"]["exit_code"] == 127 and rec["claude"]["test"]["exit_code"] == 127
    assert rec["cost"]["known_microusd"] == 2140 and rec["cost"]["accounted_microusd"] == 2140
    assert rec["winner"] is None and rec["patch"] is None and rec["result"] == "unresolved"
    assert rec["handoff_reason"] == "tests_failed"
    assert w.patches == [] and "store_patch" not in w.events
    assert w.notices == ["starting Darkbloom.", "handing off to Claude: tests failed."]


def test_both_agents_error_two_launches_and_no_tests(tmp_path):
    w = H.World(tmp_path, d={"agent": H.agent("agent_error", 1, None, 1000)},
                c={"agent": H.agent("agent_error", 1, None, 1000, reported=2000)})
    w.execute()
    assert w.arms_run() == ["d", "c"]
    assert w.test_calls == []
    assert w.outcome.exit_code == 1
    assert w.record()["result"] == "unresolved" and w.record()["winner"] is None


@pytest.mark.parametrize("c_script", [
    {"agent": H.agent("turn_limit", 0, 60, 1000, reported=2000)},
    {"candidate": H.cand(b"x", ("README.md",), ())},
    {"test": H.result_test("timeout", None, 1000)},
])
def test_claude_red_is_final_no_third_attempt(tmp_path, c_script):
    w = H.World(tmp_path, d={"agent": H.agent("agent_error", 1, None, 1000)}, c=c_script)
    w.execute()
    assert w.arms_run() == ["d", "c"]
    assert len(w.allowance_calls) == 1
    assert w.outcome.exit_code == 1 and w.record()["result"] == "unresolved"
    assert w.patches == []


# ------------------------------------------------- stop, never hand off

STOPS = [
    # id, where the failure is injected, exit, error code, Darkbloom attempt status
    ("workspace", lambda: {"create_error": err("workspace_failed")}, 3, "workspace_failed", "infra_error"),
    ("bridge", lambda: {"bridge_error": err("bridge_failed")}, 3, "bridge_failed", "infra_error"),
    ("launch", lambda: {"agent": err("agent_launch_failed")}, 3, "agent_launch_failed", "infra_error"),
    ("sandbox", lambda: {"agent": err("sandbox_failed")}, 3, "sandbox_failed", "infra_error"),
    ("testlaunch", lambda: {"test": err("test_launch_failed")}, 3, "test_launch_failed", "infra_error"),
    ("accounting", lambda: {"agent": err("accounting_error")}, 3, "accounting_error", "accounting_error"),
    ("accounting_status", lambda: {"agent": H.agent("accounting_error", None, None, 100)}, 3,
     "accounting_error", "accounting_error"),
    ("budget_raise", lambda: {"agent": err("budget_exhausted"), "charge": False}, 4, "budget_exhausted",
     "budget_limit"),
    ("budget_status", lambda: {"agent": H.agent("budget_limit", None, None, 100)}, 4, "budget_exhausted",
     "budget_limit"),
]


@pytest.mark.parametrize("sid,script,exit_code,code,status", STOPS, ids=[s[0] for s in STOPS])
def test_condition_that_stops_the_run_never_starts_claude(tmp_path, sid, script, exit_code, code, status):
    w = H.World(tmp_path, d=script())
    w.execute()
    assert "c" not in w.arms_run()
    assert w.allowance_calls == []
    assert not any(c[2] == "c" for c in w.create_calls)
    assert w.outcome.exit_code == exit_code
    assert w.outcome.error == code
    rec = w.record()
    assert rec["error"] == code and rec["exit_code"] == exit_code
    # Ruling 50: an accounting violation is its own result, not a generic error.
    expected = {"budget_exhausted": "budget_exhausted", "accounting_error": "accounting_error"}.get(code, "error")
    assert rec["result"] == expected
    assert rec["darkbloom"]["status"] == status
    assert rec["claude"]["status"] == "not_started"
    assert rec["handoff_reason"] is None and rec["winner"] is None and rec["patch"] is None
    assert not any(n.startswith("handing off") for n in w.notices)
    assert w.patches == []
    assert w.all_workspaces_removed()
    assert all(h.stopped == 1 for h in w.handles)


def test_an_invalid_candidate_is_an_agent_error_and_hands_off(tmp_path):
    # Ruling 46: a tampered or invalid candidate is the agent's failure, so Claude gets the task.
    # This row sat in STOPS as an infrastructure stop before review round 1.
    w = H.World(tmp_path, d={"candidate": err("candidate_invalid")})
    w.execute()
    assert w.arms_run() == ["d", "c"]
    rec = w.record()
    assert rec["darkbloom"]["status"] == "agent_error"
    assert rec["handoff_reason"] == "agent_error"
    assert w.all_workspaces_removed()


def test_price_failure_stops_before_any_agent(tmp_path):
    w = H.World(tmp_path, price_error=err("price_unavailable"))
    w.execute()
    assert w.agent_calls == [] and w.outcome.exit_code == 3 and w.outcome.error == "price_unavailable"
    assert w.bridge_calls == []


def test_claude_allowance_budget_exhausted_stops_the_run_with_exit_4(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, allowance_error=err("budget_exhausted"))
    w.execute()
    rec = w.record()
    assert w.arms_run() == ["d"]
    assert w.outcome.exit_code == 4 and w.outcome.error == "budget_exhausted"
    assert rec["result"] == "budget_exhausted" and rec["error"] == "budget_exhausted"
    assert rec["claude"]["status"] in ("not_started", "budget_limit")
    assert rec["darkbloom"]["status"] == "tests_failed"
    assert rec["cost"]["known_microusd"] == 140
    assert not any(n.startswith("handing off") for n in w.notices)
    assert rec["winner"] is None and w.patches == []


def test_claude_allowance_spend_unavailable_is_an_error_not_a_handoff(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, allowance_error=err("spend_unavailable"))
    w.execute()
    assert w.arms_run() == ["d"]
    assert w.outcome.exit_code == 3 and w.outcome.error == "spend_unavailable"
    assert not any(n.startswith("handing off") for n in w.notices)


def test_budget_stop_during_claude_keeps_darkbloom_cost(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, c={"agent": err("budget_exhausted")})
    w.execute()
    rec = w.record()
    assert w.outcome.exit_code == 4 and rec["result"] == "budget_exhausted"
    assert rec["claude"]["status"] == "budget_limit"
    assert rec["darkbloom"]["known_microusd"] == 140
    assert rec["handoff_reason"] == "tests_failed"
    assert w.all_workspaces_removed()


def test_infrastructure_error_during_claude_stops_with_exit_3(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, c={"agent": err("agent_launch_failed")})
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "agent_launch_failed"
    assert w.record()["claude"]["status"] == "infra_error"
    assert w.record()["darkbloom"]["status"] == "tests_failed"
    assert w.arms_run() == ["d", "c"]


def test_claude_charge_above_its_reservation_is_an_accounting_error(tmp_path):
    # The relay reserved 500 for one request and settled 2,000: it latches and the runner says so.
    row = dict(RELAY_ROW, reserved_microusd=500, known_microusd=2000)
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)},
                c={"agent": H.agent("accounting_error", 0, None, 1000), "reserve": 500,
                   "charge": 2000, "calls": [row]})
    w.execute()
    rec = w.record()
    assert w.outcome.exit_code == 3 and w.outcome.error == "accounting_error"
    assert rec["claude"]["status"] == "accounting_error"
    assert rec["claude"]["known_microusd"] == 2000
    assert rec["winner"] is None and w.patches == []
    assert w.all_workspaces_removed()
    assert all(h.stopped == 1 for h in w.relay_handles)


def test_unexpected_exception_is_internal_error_without_its_text(tmp_path):
    w = H.World(tmp_path, d={"agent": RuntimeError("boom-secret-text")})
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "internal_error"
    assert "boom-secret-text" not in H.all_text(w)
    assert "c" not in w.arms_run()
    assert w.all_workspaces_removed()
    assert all(h.stopped == 1 for h in w.handles)


# --------------------------------------------------- darkbloom only / claude only


@pytest.mark.parametrize("variant", ["mode", "key"])
def test_darkbloom_only_green(tmp_path, variant):
    kw = {"mode": "darkbloom_only"} if variant == "mode" else {"anthropic": False}
    w = run(tmp_path, **kw)
    assert w.arms_run() == ["d"] and w.outcome.exit_code == 0
    rec = w.record()
    assert rec["winner"] == "darkbloom" and rec["claude"]["status"] == "not_started"
    if variant == "mode":
        assert rec["mode"] == "darkbloom_only"


@pytest.mark.parametrize("rid", RED_IDS)
@pytest.mark.parametrize("variant", ["mode", "key"])
def test_darkbloom_only_red_ends_unresolved_exit_1_without_claude(tmp_path, rid, variant):
    kw = {"mode": "darkbloom_only"} if variant == "mode" else {"anthropic": False}
    w, _, _ = red_world(tmp_path, rid, **kw)
    w.execute()
    rec = w.record()
    assert w.arms_run() == ["d"]
    assert w.allowance_calls == []
    assert not any(c[2] == "c" for c in w.create_calls)
    assert w.outcome.exit_code == 1 and w.outcome.error is None
    assert rec["result"] == "unresolved" and rec["winner"] is None and rec["patch"] is None
    assert rec["darkbloom"]["status"] == rid
    assert rec["handoff_reason"] is None
    assert rec["claude"]["status"] == "not_started"
    assert rec["cost"]["known_microusd"] == 140
    assert w.notices == ["starting Darkbloom."]
    assert w.patches == []


def test_cascade_never_prints_the_missing_key_notice(tmp_path):
    w = run(tmp_path, anthropic=False)
    assert not any("ANTHROPIC" in n for n in w.notices)


def test_claude_only_mode_skips_darkbloom_entirely(tmp_path):
    w = run(tmp_path, mode="claude_only")
    assert w.arms_run() == ["c"] and w.bridge_calls == [] and w.price_calls == []
    rec = w.record()
    assert rec["mode"] == "claude_only" and rec["price"] is None
    assert rec["darkbloom"]["status"] == "not_started" and rec["winner"] == "claude"
    assert w.outcome.exit_code == 0


# ------------------------------------------------------------ patch delivery


def test_default_run_saves_and_offers_the_patch_without_touching_the_checkout(tmp_path):
    w = H.World(tmp_path)
    before = w.repo_listing()
    w.execute()
    assert w.apply_calls == []
    assert "notify:applying the winning patch." not in w.events
    assert w.record()["patch"]["applied"] is False and w.record()["apply_requested"] is False
    assert w.repo_listing() == before
    assert w.outcome.exit_code == 0


def test_apply_installs_the_winning_patch_once(tmp_path):
    w = run(tmp_path, apply=True)
    assert len(w.apply_calls) == 1
    repo, candidate = w.apply_calls[0]
    assert repo == w.repo and candidate.patch == H.D_PATCH
    assert w.notices == ["starting Darkbloom.", "applying the winning patch."]
    rec = w.record()
    assert rec["patch"]["applied"] is True and rec["apply_requested"] is True
    assert rec["result"] == "resolved" and w.outcome.exit_code == 0 and w.outcome.error is None


def test_apply_comes_after_the_patch_is_saved_and_is_announced_right_before(tmp_path):
    w = run(tmp_path, apply=True)
    assert w.index("store_patch") < w.index("notify:applying the winning patch.") < w.index("apply")
    assert w.events.count("apply") == 1 and w.notices.count("applying the winning patch.") == 1


def test_apply_installs_claudes_patch_when_claude_wins(tmp_path):
    w = H.World(tmp_path, apply=True, d={"test": H.result_test("failed", 1, 1000)})
    w.execute()
    assert len(w.apply_calls) == 1 and w.apply_calls[0][1].patch == H.C_PATCH
    assert w.record()["winner"] == "claude" and w.record()["patch"]["applied"] is True


def test_apply_is_not_attempted_when_nothing_won(tmp_path):
    w = H.World(tmp_path, apply=True, d={"test": H.result_test("failed", 1, 1000)},
                c={"test": H.result_test("failed", 1, 1000)})
    w.execute()
    assert w.apply_calls == []
    assert "notify:applying the winning patch." not in w.events
    assert w.outcome.exit_code == 1


@pytest.mark.parametrize("code", ["checkout_changed", "apply_failed"])
def test_failed_apply_keeps_the_saved_patch_and_exits_5(tmp_path, code):
    w = run(tmp_path, apply=True, apply_error=err(code))
    assert w.events.count("apply") == 1
    assert w.outcome.exit_code == 5 and w.outcome.error == code
    rec = w.record()
    assert rec["result"] == "apply_failed" and rec["error"] == code and rec["exit_code"] == 5
    assert rec["winner"] == "darkbloom"
    assert rec["patch"] is not None and rec["patch"]["applied"] is False
    assert w.patches == [H.D_PATCH]
    assert w.all_workspaces_removed()


# ------------------------------------------------------------------- cleanup


def test_green_run_removes_its_workspace_once(tmp_path):
    w = run(tmp_path)
    assert w.removed == ["d"] and w.all_workspaces_removed()


def test_handoff_run_removes_both_workspaces_once_each(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    assert sorted(w.removed) == ["c", "d"] and w.all_workspaces_removed()


def test_winning_workspace_is_removed_only_after_the_patch_is_saved(tmp_path):
    w = run(tmp_path)
    assert w.index("capture:d") < w.index("store_patch") < w.index("remove:d")


def test_record_is_written_after_cleanup(tmp_path):
    w = run(tmp_path)
    assert w.events[-1] == "store_record" and w.index("remove:d") < len(w.events) - 1
    assert w.records[-1]["cleanup"] == "complete" and w.records[-1] == w.record()


EXCEPTIONS = [
    ("create_workspace_d", {"create_error": RuntimeError("boom")}),
    ("start_bridge", {"bridge_error": RuntimeError("boom")}),
    ("run_agent", {"agent": RuntimeError("boom")}),
    ("capture", {"candidate": RuntimeError("boom")}),
    ("run_test", {"test": RuntimeError("boom")}),
]


@pytest.mark.parametrize("name,script", EXCEPTIONS, ids=[e[0] for e in EXCEPTIONS])
def test_every_workspace_is_removed_when_a_service_raises(tmp_path, name, script):
    w = H.World(tmp_path, d=script)
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "internal_error"
    assert w.all_workspaces_removed()
    assert len(w.removed) == len(set(w.removed)) == len(w.ws)
    assert all(h.stopped == 1 for h in w.handles)
    assert "c" not in w.arms_run()


@pytest.mark.parametrize("where", ["agent", "capture", "test"])
def test_every_workspace_is_removed_when_claudes_attempt_raises(tmp_path, where):
    script = {"agent": {"agent": RuntimeError("boom")}, "capture": {"candidate": RuntimeError("boom")},
              "test": {"test": RuntimeError("boom")}}[where]
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, c=script)
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "internal_error"
    assert sorted(w.removed) == ["c", "d"] and w.all_workspaces_removed()
    assert w.record()["darkbloom"]["known_microusd"] == 140


def test_every_workspace_is_removed_when_storing_the_patch_fails(tmp_path):
    w = H.World(tmp_path, store_patch_error=err("storage_failed"))
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "storage_failed"
    assert w.all_workspaces_removed()
    assert w.apply_calls == []


def test_removal_failure_still_removes_the_other_workspace_and_exits_3(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, remove_errors={"d": err("cleanup_failed")})
    w.execute()
    assert sorted(w.removed) == ["c", "d"]
    rec = w.record()
    assert w.outcome.exit_code == 3 and w.outcome.error == "cleanup_failed"
    assert rec["cleanup"] == "failed" and rec["error"] == "cleanup_failed"
    assert rec["winner"] == "claude" and rec["patch"] is not None and w.patches == [H.C_PATCH]


def test_cleanup_failure_on_an_unresolved_run_changes_exit_1_to_3(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)}, c={"test": H.result_test("failed", 1, 1000)},
                remove_errors={"c": err("cleanup_failed")})
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "cleanup_failed"
    assert w.record()["cleanup"] == "failed"


def test_cleanup_failure_after_apply_failure_keeps_exit_5(tmp_path):
    w = H.World(tmp_path, apply=True, apply_error=err("apply_failed"), remove_errors={"d": err("cleanup_failed")})
    w.execute()
    assert w.outcome.exit_code == 5 and w.outcome.error == "apply_failed"
    assert w.record()["cleanup"] == "failed"


# ---------------------------------------------------------------- notices


def test_notices_in_order_for_a_handoff_with_apply(tmp_path):
    w = H.World(tmp_path, apply=True, d={"agent": H.agent("turn_limit", 0, 60, 1000)})
    w.execute()
    assert w.notices == ["starting Darkbloom.", "handing off to Claude: turn limit reached.",
                         "applying the winning patch."]
    order = [e for e in w.events if e.startswith("notify:") or e in ("run_agent:d", "run_agent:c", "apply")]
    assert order == ["notify:starting Darkbloom.", "run_agent:d",
                     "notify:handing off to Claude: turn limit reached.", "run_agent:c",
                     "notify:applying the winning patch.", "apply"]


def test_each_notice_at_most_once(tmp_path):
    w = H.World(tmp_path, apply=True, d={"test": H.result_test("failed", 1, 1000)})
    w.execute()
    assert len(set(w.notices)) == len(w.notices)


def test_notices_carry_no_key_task_or_command(tmp_path):
    w = H.World(tmp_path, apply=True, d={"test": H.result_test("failed", 1, 1000)})
    w.execute()
    text = "\n".join(w.notes)
    for secret in (H.D_KEY, H.C_KEY, H.TASK, H.TEST_CMD):
        assert secret not in text


def test_notify_is_optional(tmp_path):
    import importlib

    w = H.World(tmp_path)
    cascade = importlib.import_module("bloomcall.cascade")
    out = cascade.execute(w.request, w.repo, w.credentials, w.run_dir, w.services)
    assert out.exit_code == 0


# ------------------------------------------------------------ run state


def test_first_record_is_written_before_any_paid_work(tmp_path):
    w = run(tmp_path)
    first = w.records[0]
    assert first["state"] == "preflight" and first["finished_at"] is None
    assert first["result"] == "running" and first["exit_code"] is None and first["cleanup"] == "pending"
    assert w.index("store_record") < w.index("run_agent:d")
    assert w.index("store_record") < w.index("start_bridge")


def test_state_is_checkpointed_before_each_agent(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    assert w.record_at_agent["d"]["state"] == "darkbloom"
    assert w.record_at_agent["c"]["state"] == "claude"
    assert w.record_at_agent["c"]["handoff_reason"] == "tests_failed"
    assert w.record_at_agent["c"]["darkbloom"]["status"] == "tests_failed"


def test_states_only_move_forward_and_end_finished(tmp_path):
    w = H.World(tmp_path, apply=True, d={"test": H.result_test("failed", 1, 1000)})
    w.execute()
    idx = [H.STATES.index(r["state"]) for r in w.records]
    assert idx == sorted(idx)
    assert w.records[-1]["state"] == "finished"
    assert "claude" in [r["state"] for r in w.records]


def test_every_checkpoint_is_a_complete_serializable_record(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)})
    w.execute()
    assert len(w.records) >= 4
    for rec in w.records[:-1]:
        H.validate_record(rec, w.request, final=False)
    H.validate_record(w.records[-1], w.request, final=True)


def test_storage_failure_before_the_first_checkpoint_prevents_paid_work(tmp_path):
    w = H.World(tmp_path, store_record_error=lambda world: True)
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "storage_failed"
    assert w.agent_calls == [] and w.bridge_calls == []
    assert w.all_workspaces_removed()


def test_later_storage_failure_prevents_further_paid_work(tmp_path):
    w = H.World(tmp_path, d={"test": H.result_test("failed", 1, 1000)},
                store_record_error=lambda world: "run_test:d" in world.events)
    w.execute()
    assert w.outcome.exit_code == 3 and w.outcome.error == "storage_failed"
    assert w.arms_run() == ["d"]
    assert w.all_workspaces_removed()


# ------------------------------------------------------------------ the record


def _scenarios(tmp_path):
    out = {}

    def make(name, **kw):
        sub = tmp_path / name
        sub.mkdir()
        w = H.World(sub, **kw)
        w.execute()
        out[name] = w

    make("green")
    make("green_apply", apply=True)
    make("handoff", d={"test": H.result_test("failed", 1, 1000)})
    make("handoff_apply", apply=True, d={"agent": H.agent("agent_error", 1, None, 1000)})
    make("failed", d={"test": H.result_test("failed", 127, 1000)}, c={"test": H.result_test("failed", 127, 1000)})
    make("failed_agents", d={"agent": H.agent("agent_error", 1, None, 1000)},
         c={"agent": H.agent("agent_error", 1, None, 1000, reported=2000)})
    make("budget", d={"agent": err("budget_exhausted"), "charge": False})
    make("budget_claude", d={"test": H.result_test("failed", 1, 1000)}, allowance_error=err("budget_exhausted"))
    make("infra", d={"create_error": err("workspace_failed")})
    make("apply_failed", apply=True, apply_error=err("checkout_changed"))
    make("darkbloom_only", mode="darkbloom_only", d={"test": H.result_test("failed", 1, 1000)})
    return out


def test_record_matches_the_schema_for_green_handed_off_failed_budget_and_error_runs(tmp_path):
    worlds = _scenarios(tmp_path)
    for name, w in worlds.items():
        rec = w.record()
        H.validate_record(rec, w.request, final=True)
        assert w.records[-1] == rec, name
        assert rec["run_id"] == H.RUN_ID and rec["base_commit"] == H.BASE, name
        assert rec["tool_version"] == "0.1.0" and rec["schema_version"] == 1, name


def test_green_record_is_the_spec_example_where_the_fixtures_allow(tmp_path):
    w = run(tmp_path)
    rec = w.record()
    assert rec["state"] == "finished" and rec["mode"] == "cascade"
    assert rec["started_at"] == "2026-11-10T12:00:00.000Z"
    assert rec["finished_at"] == "2026-11-10T12:00:09.000Z"
    assert rec["elapsed_ms"] == 9000
    assert rec["limits"] == {"turns": 60, "seconds": 1800, "budget_microusd": 3000000}
    assert rec["task_sha256"] == H.sha(H.TASK) and rec["test_sha256"] == H.sha(H.TEST_CMD)
    assert rec["claude"] == {
        "model": "claude-opus-5-5", "status": "not_started", "started_at": None, "finished_at": None,
        "elapsed_ms": 0, "agent_exit": None, "agent_turns": None, "agent_elapsed_ms": 0,
        "changed_files": None, "source_files": None,
        "test": {"status": "not_run", "exit_code": None, "elapsed_ms": 0},
        "known_microusd": 0, "unknown_microusd": 0, "active_microusd": 0,
        "input_tokens": None, "output_tokens": None, "calls": [],
    }
    assert rec["result"] == "resolved" and rec["error"] is None and rec["exit_code"] == 0
    assert rec["cleanup"] == "complete"


def test_handed_off_record_orders_attempts_and_timing(tmp_path):
    w, _, _ = red_world(tmp_path, "tests_failed")
    w.execute()
    rec = w.record()
    d, c = rec["darkbloom"], rec["claude"]
    assert d["started_at"] == "2026-11-10T12:00:00.000Z" and d["finished_at"] == "2026-11-10T12:00:09.000Z"
    assert c["started_at"] == "2026-11-10T12:00:09.000Z" and c["finished_at"] == "2026-11-10T12:00:18.000Z"
    assert d["elapsed_ms"] == 9000 and c["elapsed_ms"] == 9000
    assert rec["elapsed_ms"] == 18000 and rec["finished_at"] == "2026-11-10T12:00:18.000Z"
    assert c["agent_exit"] == 0 and c["agent_turns"] == 2 and c["agent_elapsed_ms"] == 8000
    assert c["changed_files"] == 1 and c["source_files"] == 1
    assert c["test"] == {"status": "passed", "exit_code": 0, "elapsed_ms": 1000}


def test_record_run_id_comes_from_the_run_directory(tmp_path):
    w = run(tmp_path)
    assert w.record()["run_id"] == w.run_dir.name == H.RUN_ID


def test_record_holds_no_secret_task_command_path_or_filename(tmp_path):
    for name, w in _scenarios(tmp_path).items():
        text = H.all_text(w)
        for forbidden in (H.D_KEY, H.C_KEY, H.TASK, H.TEST_CMD, str(w.repo_root), str(w.tmp),
                          "src/parser.py", "parser.py"):
            assert forbidden not in text, (name, forbidden)


def test_records_hold_the_patch_reference_never_its_bytes(tmp_path):
    w = run(tmp_path)
    assert "darkbloom-fix" not in H.all_text(w)


def test_unsettled_reservation_shows_in_unknown_not_known(tmp_path):
    w = H.World(tmp_path, d={"charge": None, "reserve": 5000})
    w.execute()
    rec = w.record()
    assert rec["darkbloom"]["known_microusd"] == 0 and rec["darkbloom"]["unknown_microusd"] == 5000
    assert rec["cost"]["accounted_microusd"] == 5000 and rec["winner"] == "darkbloom"


# ---------------------------------------------------------------- signals


@pytest.fixture
def sentinels():
    def a(*_):
        pass

    def b(*_):
        pass

    old = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    signal.signal(signal.SIGINT, a)
    signal.signal(signal.SIGTERM, b)
    try:
        yield (a, b)
    finally:
        signal.signal(signal.SIGINT, old[0])
        signal.signal(signal.SIGTERM, old[1])


def test_handlers_are_installed_during_the_run_and_restored_after(tmp_path, sentinels):
    seen = {}

    def peek(world, ws):
        seen["int"] = signal.getsignal(signal.SIGINT)
        seen["term"] = signal.getsignal(signal.SIGTERM)
        return H.agent()

    w = H.World(tmp_path, d={"agent": peek})
    w.execute()
    for key in ("int", "term"):
        assert callable(seen[key]) and seen[key] not in sentinels
    assert signal.getsignal(signal.SIGINT) is sentinels[0]
    assert signal.getsignal(signal.SIGTERM) is sentinels[1]


@pytest.mark.parametrize("script", [{"agent": RuntimeError("boom")}, {"agent": err("budget_exhausted"), "charge": False}])
def test_handlers_are_restored_on_error_paths(tmp_path, sentinels, script):
    w = H.World(tmp_path, d=script)
    w.execute()
    assert signal.getsignal(signal.SIGINT) is sentinels[0]
    assert signal.getsignal(signal.SIGTERM) is sentinels[1]


SIGNALS = [(signal.SIGINT, 130), (signal.SIGTERM, 143)]
WHERE = ["d_agent", "d_test", "c_agent", "c_test"]


def _signal_world(tmp_path, signum, where):
    def hit_agent(world, ws):
        world.fire(signum)
        return H.agent("cancelled", -2, None, 100)

    def hit_test(world, ws):
        world.fire(signum)
        return H.result_test("cancelled", None, 100)

    red_d = {"test": H.result_test("failed", 1, 1000)}
    if where == "d_agent":
        return H.World(tmp_path, d={"agent": hit_agent})
    if where == "d_test":
        return H.World(tmp_path, d={"test": hit_test})
    if where == "c_agent":
        return H.World(tmp_path, d=red_d, c={"agent": hit_agent})
    return H.World(tmp_path, d=red_d, c={"test": hit_test})


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("signum,code", SIGNALS)
def test_signal_cancels_the_run_and_keeps_the_record(tmp_path, sentinels, signum, code, where):
    w = _signal_world(tmp_path, signum, where)
    before = w.repo_listing()
    w.execute()
    rec = w.record()
    assert w.outcome.exit_code == code and w.outcome.error == "cancelled"
    assert rec["result"] == "cancelled" and rec["error"] == "cancelled" and rec["exit_code"] == code
    assert rec["state"] == "finished" and rec["cleanup"] == "complete"
    assert rec["winner"] is None and rec["patch"] is None and w.patches == []
    H.validate_record(rec, w.request, final=True)
    assert w.records[-1] == rec
    assert w.all_workspaces_removed() and all(h.stopped == 1 for h in w.handles)
    assert w.repo_listing() == before
    assert w.apply_calls == []
    assert signal.getsignal(signal.SIGINT) is sentinels[0]
    assert signal.getsignal(signal.SIGTERM) is sentinels[1]


@pytest.mark.parametrize("where", WHERE)
def test_cancellation_never_hands_off(tmp_path, sentinels, where):
    w = _signal_world(tmp_path, signal.SIGINT, where)
    w.execute()
    expected = ["d"] if where.startswith("d_") else ["d", "c"]
    assert w.arms_run() == expected
    if where.startswith("d_"):
        assert w.allowance_calls == []
        assert not any(n.startswith("handing off") for n in w.notices)
        assert w.record()["handoff_reason"] is None


@pytest.mark.parametrize("where", WHERE)
def test_cancelled_attempt_status_and_paid_cost_are_kept(tmp_path, sentinels, where):
    w = _signal_world(tmp_path, signal.SIGINT, where)
    w.execute()
    rec = w.record()
    arm = "darkbloom" if where.startswith("d_") else "claude"
    assert rec[arm]["status"] == "cancelled"
    assert rec["darkbloom"]["known_microusd"] == 140
    if where.endswith("_test"):
        assert rec[arm]["test"]["status"] == "cancelled" and rec[arm]["test"]["exit_code"] is None


def test_a_raised_keyboard_interrupt_is_also_a_cancellation(tmp_path, sentinels):
    w = H.World(tmp_path, d={"agent": KeyboardInterrupt()})
    w.execute()
    assert w.outcome.exit_code == 130 and w.outcome.error == "cancelled"
    assert w.record()["result"] == "cancelled"
    assert w.all_workspaces_removed()
    assert signal.getsignal(signal.SIGINT) is sentinels[0]


# ------------------------------------------------------------------ keys


def test_no_key_value_appears_anywhere_the_cascade_writes(tmp_path):
    for name, w in _scenarios(tmp_path).items():
        text = H.all_text(w)
        assert H.D_KEY not in text and H.C_KEY not in text, name
        assert H.D_KEY not in repr(w.events) and H.C_KEY not in repr(w.events)
        for patch in w.patches:
            assert H.D_KEY.encode() not in patch and H.C_KEY.encode() not in patch
