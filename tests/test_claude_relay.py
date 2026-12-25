"""Acceptance tests R1 to R11 for the metered Claude relay (spec 0012).

Interface relied on (nothing else is assumed):

    bloomcall.claude_relay.start_claude_relay(key, spend, deadline, *,
            upstream="https://api.anthropic.com", opener=None, clock=time.monotonic) -> handle
    handle.url                 "http://127.0.0.1:<port>", the relay's base URL
    handle.client_key          random per-attempt string; the only x-api-key the relay accepts
    handle.calls               list of row dicts, one per metered POST /v1/messages, with the
                               bridge's fields (reservation, request, try, started_at, elapsed_ms,
                               status, http_status, prompt_bytes, max_tokens, input_tokens,
                               output_tokens, reserved_microusd, known_microusd, unknown_microusd)
                               plus kind == "relay"
    handle.accounting_error    True after a known charge above its reservation
    handle.budget_denied       True after a request that cannot fit even 1,024 output tokens
    handle.leak_detected       False
    handle.stop()
    bloomcall.claude_relay.PRICES[model] -> {"input", "output", "cache_read", "cache_write_5m",
            "cache_write_1h"}, integer micro-dollars per million tokens

`spend` is bloomcall.limits.SpendGuard; the relay reserves and settles through
spend.reserve(arm, microusd) and spend.settle(reservation, actual_or_None), as the bridge does.
Upstream is upstream + "/v1/messages/count_tokens" and upstream + "/v1/messages", with header
x-api-key set to the real key. Arithmetic: one ceiling per request over the exact sum of
tokens * rate, divided by one million.

Wiring relied on (R8, R11):
  runner._agent_env("c", workspace, credentials, relay) sets ANTHROPIC_BASE_URL = relay.url and
      ANTHROPIC_API_KEY = relay.client_key; the relay handle travels in run_agent's `bridge`
      argument, as the bridge does for arm d.
  runner.run_agent("c", ...) narrows the sandbox to the relay's loopback port exactly as arm d
      is narrowed to the bridge's, and stops the agent as soon as a relay latch is set.
  cli.main with services=None reads BLOOMCALL_TEST_ANTHROPIC_URL from the env it is given and
      uses it as the relay's `upstream` (the Anthropic twin of BLOOMCALL_TEST_DARKBLOOM_URL).

Everything is offline: scripted loopback servers on 127.0.0.1 stand in for Anthropic and
Darkbloom. Nothing here reaches either.
"""
import http.client
import http.server
import importlib
import json
import logging
import os
import shutil
import socket
import stat
import sys
import threading
import time
import types
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "claude_relay"
AGENT_FIXTURE = HERE / "fixtures" / "agent" / "claude"


class _Lazy(object):
    """Import on first attribute access, so a missing module fails the test, not collection."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attr):
        return getattr(importlib.import_module(self._name), attr)


relay = _Lazy("bloomcall.claude_relay")
runner = _Lazy("bloomcall.runner")
contracts = _Lazy("bloomcall.contracts")

REAL_KEY = "sk-ant-api03-RELAY-REAL-SENTINEL-4c7e19a2b8"
OPUS = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"

OPUS_PRICES = {"input": 4_000_000, "output": 20_000_000, "cache_read": 200_000,
               "cache_write_5m": 5_000_000, "cache_write_1h": 8_000_000}
HAIKU_PRICES = {"input": 500_000, "output": 2_500_000, "cache_read": 500_000,
                "cache_write_5m": 625_000, "cache_write_1h": 1_000_000}

ROW_FIELDS = ("reservation", "request", "try", "started_at", "elapsed_ms", "status", "http_status",
              "prompt_bytes", "max_tokens", "input_tokens", "output_tokens", "reserved_microusd",
              "known_microusd", "unknown_microusd")


# ------------------------------------------------------------------------------ arithmetic


def cost(model, **tokens):
    """Micro-dollars for a token mix at relay.PRICES[model]: exact sum, one ceiling."""
    rates = relay.PRICES[model]
    numerator = sum(rates[name] * count for name, count in tokens.items())
    return -(-numerator // 1_000_000)


# ------------------------------------------------------------------------------ scripted upstream


class Reply(object):
    def __init__(self, status, body, ctype="application/json"):
        self.status, self.body, self.ctype = status, body, ctype


def jreply(status, obj):
    return Reply(status, json.dumps(obj).encode())


class Seen(object):
    def __init__(self, path, headers, raw):
        self.path, self.headers, self.raw = path, headers, raw
        try:
            self.body = json.loads(raw.decode("utf-8"))
        except ValueError:
            self.body = None


def _usage_start(input_tokens, cache_read, cache_creation, split):
    usage = {"input_tokens": input_tokens, "output_tokens": 1}
    if cache_read is not None:
        usage["cache_read_input_tokens"] = cache_read
    if cache_creation is not None:
        usage["cache_creation_input_tokens"] = cache_creation
    if split is not None:
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": split[0],
                                   "ephemeral_1h_input_tokens": split[1]}
    return usage


def sse(input_tokens=2000, output_tokens=300, cache_read=None, cache_creation=None, split=None,
        model=OPUS, early_delta=True):
    """A Messages stream. The first message_delta carries a stale count: only the last is read."""
    events = []

    def ev(name, data):
        data = dict(data, type=name)
        events.append("event: %s\ndata: %s\n\n" % (name, json.dumps(data)))

    ev("message_start", {"message": {"id": "msg_01", "type": "message", "role": "assistant",
                                     "model": model, "content": [], "stop_reason": None,
                                     "usage": _usage_start(input_tokens, cache_read,
                                                           cache_creation, split)}})
    ev("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}})
    ev("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": "hello"}})
    ev("content_block_stop", {"index": 0})
    if early_delta:
        ev("message_delta", {"delta": {"stop_reason": None}, "usage": {"output_tokens": 7}})
    ev("message_delta", {"delta": {"stop_reason": "end_turn"},
                         "usage": {"output_tokens": output_tokens}})
    ev("message_stop", {})
    return "".join(events).encode()


def sse_reply(**kw):
    return Reply(200, sse(**kw), "text/event-stream")


def message_json(input_tokens=2000, output_tokens=300, cache_read=None, cache_creation=None,
                 split=None, model=OPUS):
    usage = _usage_start(input_tokens, cache_read, cache_creation, split)
    usage["output_tokens"] = output_tokens
    return {"id": "msg_01", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn",
            "usage": usage}


class Upstream(object):
    """Loopback stand-in for api.anthropic.com. Records every request it receives."""

    def __init__(self):
        self.requests = []
        self.lock = threading.Lock()
        self.count = lambda body: jreply(200, {"input_tokens": 2000})
        self.default = lambda body: sse_reply()
        self.queue = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                path = self.path.split("?", 1)[0]
                seen = Seen(path, {k.lower(): v for k, v in self.headers.items()}, raw)
                with outer.lock:
                    outer.requests.append(seen)
                    pick = outer.queue.pop(0) if (path == "/v1/messages" and outer.queue) else None
                if path == "/v1/messages/count_tokens":
                    rep = outer.count(seen.body)
                elif path == "/v1/messages":
                    rep = pick if pick is not None else outer.default(seen.body)
                    if callable(rep):
                        rep = rep(seen.body)
                else:
                    rep = jreply(404, {"error": "not found"})
                if rep is None:  # drop the connection without answering
                    self.close_connection = True
                    return
                self.send_response(rep.status)
                self.send_header("Content-Type", rep.ctype)
                self.send_header("Content-Length", str(len(rep.body)))
                self.end_headers()
                self.wfile.write(rep.body)

            do_POST = _handle
            do_GET = _handle

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def msgs(self):
        with self.lock:
            return [r for r in self.requests if r.path == "/v1/messages"]

    def counts(self):
        with self.lock:
            return [r for r in self.requests if r.path == "/v1/messages/count_tokens"]

    def everything(self):
        with self.lock:
            return list(self.requests)

    def set_count(self, tokens):
        self.count = lambda body: jreply(200, {"input_tokens": tokens})


# ------------------------------------------------------------------------------ rig


class Resp(object):
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body

    def json(self):
        return json.loads(self.body.decode("utf-8"))


class Rig(object):
    def __init__(self, limit, **start_kw):
        from bloomcall.limits import SpendGuard

        reserves = []

        class SpyGuard(SpendGuard):
            def reserve(self, arm, maximum_microusd):
                number = SpendGuard.reserve(self, arm, maximum_microusd)
                reserves.append(maximum_microusd)
                return number

        self.reserves = reserves
        self.up = Upstream()
        self.guard = SpyGuard(limit, lambda: None)
        start_kw.setdefault("upstream", self.up.url)
        self.handle = relay.start_claude_relay(REAL_KEY, self.guard, time.monotonic() + 120, **start_kw)
        self.port = urlparse(self.handle.url).port

    def request(self, method, path, body=None, key="client", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = {"content-type": "application/json", "anthropic-version": "2023-06-01"}
        if key == "client":
            key = self.handle.client_key
        if key is not None:
            hdrs["x-api-key"] = key
        hdrs.update(headers or {})
        raw = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        try:
            conn.request(method, path, body=raw, headers=hdrs)
            r = conn.getresponse()
            return Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        finally:
            conn.close()

    def post(self, path, body=None, key="client", headers=None):
        return self.request("POST", path, body, key, headers)

    def send(self, body=None, **kw):
        return self.post("/v1/messages", req() if body is None else body, **kw)

    def rows(self, n=1, timeout=10.0):
        """Wait for n settled rows (a stream may finish before the relay has settled)."""
        end = time.monotonic() + timeout
        while time.monotonic() < end and len(self.handle.calls) < n:
            time.sleep(0.02)
        return self.handle.calls

    def wait(self, predicate, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not predicate():
            time.sleep(0.02)
        return predicate()


def req(model=OPUS, max_tokens=1000, stream=True, **extra):
    body = {"model": model, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": "hello"}]}
    if stream:
        body["stream"] = True
    body.update(extra)
    return body


@pytest.fixture
def rig():
    made = []

    def make(limit=10_000_000, **kw):
        r = Rig(limit, **kw)
        made.append(r)
        return r

    yield make
    for r in made:
        try:
            r.handle.stop()
        finally:
            r.up.stop()


# ------------------------------------------------------------------------------ handle and prices


def test_prices_table_holds_the_spec_values_in_integer_microdollars_per_million_tokens():
    assert dict(relay.PRICES[OPUS]) == OPUS_PRICES
    assert dict(relay.PRICES[HAIKU]) == HAIKU_PRICES
    assert set(relay.PRICES) == {OPUS, HAIKU}
    for table in relay.PRICES.values():
        assert all(type(v) is int for v in table.values())


def test_handle_shape_and_initial_state(rig):
    r = rig()
    h = r.handle
    assert h.url.startswith("http://127.0.0.1:") and urlparse(h.url).port
    assert isinstance(h.client_key, str) and len(h.client_key) >= 16 and h.client_key != REAL_KEY
    assert h.calls == [] and h.accounting_error is False and h.budget_denied is False
    assert h.leak_detected is False
    assert REAL_KEY not in repr(h) and REAL_KEY not in h.url and REAL_KEY not in h.client_key


def test_each_relay_gets_its_own_loopback_port_and_client_key(rig):
    a, b = rig(), rig()
    assert a.handle.client_key != b.handle.client_key and a.port != b.port


def test_stop_closes_the_port(rig):
    r = rig()
    r.handle.stop()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", r.port), timeout=2).close()


# ------------------------------------------------------------------------------ R1


def test_R1_request_that_fits_is_forwarded_once_and_settled_on_usage(rig):
    r = rig(limit=1_000_000)
    stream = sse(input_tokens=1500, output_tokens=300)
    r.up.queue.append(Reply(200, stream, "text/event-stream"))
    body = req(max_tokens=1000)
    resp = r.send(body)
    assert resp.status == 200
    assert resp.body == stream  # bytes pass through unchanged
    assert resp.headers["content-type"].startswith("text/event-stream")
    sent = r.up.msgs()
    assert len(sent) == 1
    assert sent[0].body == body
    assert sent[0].headers["x-api-key"] == REAL_KEY
    reserved = cost(OPUS, input=2000, output=1000)
    known = cost(OPUS, input=1500, output=300)
    assert (reserved, known) == (28000, 12000)
    rows = r.rows(1)
    assert len(rows) == 1
    row = rows[0]
    assert set(ROW_FIELDS) | {"kind"} <= set(row)
    assert row["kind"] == "relay" and row["request"] == 1 and row["try"] == 1
    assert row["status"] == "ok" and row["http_status"] == 200
    assert row["max_tokens"] == 1000 and row["output_tokens"] == 300
    assert row["reserved_microusd"] == reserved
    assert row["known_microusd"] == known and row["unknown_microusd"] == 0
    assert r.reserves == [reserved]
    assert r.guard.totals(None) == (known, 0)
    assert r.guard.available() == 1_000_000 - known
    assert not r.handle.accounting_error and not r.handle.budget_denied


def test_R1_count_tokens_is_called_once_on_the_same_body_without_sampling_fields(rig):
    r = rig()
    system = [{"type": "text", "text": "be brief"}]
    tools = [{"name": "Read", "description": "d", "input_schema": {"type": "object"}}]
    body = req(system=system, tools=tools, thinking={"type": "enabled", "budget_tokens": 2048},
               temperature=1)
    r.send(body)
    counts = r.up.counts()
    assert len(counts) == 1
    sent = counts[0].body
    for key in ("model", "system", "messages", "tools", "thinking"):
        assert sent[key] == body[key], key
    assert "max_tokens" not in sent and "stream" not in sent
    assert counts[0].headers["x-api-key"] == REAL_KEY
    # the metered call follows the count, never precedes it
    order = [q.path for q in r.up.everything()]
    assert order == ["/v1/messages/count_tokens", "/v1/messages"]


def test_R1_second_request_is_a_second_row_with_the_next_request_number(rig):
    r = rig()
    r.send()
    r.send()
    rows = r.rows(2)
    assert [row["request"] for row in rows] == [1, 2]
    assert [row["try"] for row in rows] == [1, 1]
    assert [row["kind"] for row in rows] == ["relay", "relay"]


def test_R1_non_streaming_json_response_is_settled_on_top_level_usage(rig):
    r = rig()
    payload = json.dumps(message_json(input_tokens=1500, output_tokens=300)).encode()
    r.up.queue.append(Reply(200, payload))
    resp = r.send(req(stream=False))
    assert resp.status == 200 and resp.body == payload
    assert resp.headers["content-type"].startswith("application/json")
    row = r.rows(1)[0]
    assert row["known_microusd"] == cost(OPUS, input=1500, output=300) == 12000
    assert row["unknown_microusd"] == 0 and row["reserved_microusd"] == 28000
    assert r.guard.totals(None) == (12000, 0)


def test_R1_anthropic_headers_reach_upstream_and_the_client_key_never_does(rig):
    r = rig()
    r.send(headers={"anthropic-beta": "prompt-caching-2024-07-31"})
    for seen in r.up.everything():
        assert seen.headers["anthropic-version"] == "2023-06-01"
        assert seen.headers["anthropic-beta"] == "prompt-caching-2024-07-31"
        assert seen.headers["x-api-key"] == REAL_KEY
        assert r.handle.client_key not in json.dumps(seen.headers)
        assert r.handle.client_key.encode() not in seen.raw


def test_count_tokens_is_forwarded_unmetered(rig):
    r = rig(limit=1_000_000)
    r.up.count = lambda body: jreply(200, {"input_tokens": 4321})
    body = {"model": OPUS, "messages": [{"role": "user", "content": "hello"}]}
    resp = r.post("/v1/messages/count_tokens", body)
    assert resp.status == 200 and resp.json() == {"input_tokens": 4321}
    seen = r.up.counts()
    assert len(seen) == 1 and seen[0].body == body and seen[0].headers["x-api-key"] == REAL_KEY
    assert r.up.msgs() == []
    assert r.reserves == [] and r.guard.totals(None) == (0, 0)
    assert r.guard.available() == 1_000_000
    assert r.handle.calls == []


# ------------------------------------------------------------------------------ R2


def test_R2_max_tokens_that_does_not_fit_is_lowered_to_the_largest_value_that_fits(rig):
    # 2,000 input tokens cost 8,000; each output token costs 20. 2,099 fits (49,980), 2,100 does not.
    r = rig(limit=49_990)
    assert cost(OPUS, input=2000, output=2099) == 49_980
    assert cost(OPUS, input=2000, output=2100) == 50_000
    body = req(max_tokens=4000)
    resp = r.send(body)
    assert resp.status == 200
    sent = r.up.msgs()
    assert len(sent) == 1
    assert sent[0].body == dict(body, max_tokens=2099)
    row = r.rows(1)[0]
    assert row["max_tokens"] == 2099 and row["reserved_microusd"] == 49_980
    assert r.reserves == [49_980]
    assert not r.handle.budget_denied and not r.handle.accounting_error
    assert r.guard.totals(None) == (cost(OPUS, input=2000, output=300), 0)


def test_R2_request_that_fits_is_not_touched(rig):
    r = rig(limit=49_990)
    body = req(max_tokens=2099)
    r.send(body)
    assert r.up.msgs()[0].body == body


def test_R2_lowering_works_on_what_is_left_after_earlier_spend(rig):
    r = rig(limit=60_000)
    r.send(req(max_tokens=1000))  # settles at 14,000 with the default stream (2,000 in, 300 out)
    assert r.rows(1)[0]["known_microusd"] == cost(OPUS, input=2000, output=300) == 14_000
    left = 60_000 - 14_000
    largest = (left - 8000) // 20
    r.send(req(max_tokens=5000))
    assert r.up.msgs()[1].body["max_tokens"] == largest == 1900


# ------------------------------------------------------------------------------ R3


def test_R3_request_that_cannot_fit_1024_output_tokens_is_refused_and_latches(rig):
    assert cost(OPUS, input=2000, output=1024) == 28_480
    r = rig(limit=28_479)
    resp = r.send(req(max_tokens=4000))
    assert resp.status == 400
    assert resp.json()["type"] == "error"
    assert r.up.msgs() == []
    assert r.handle.budget_denied is True
    assert r.handle.accounting_error is False
    assert r.guard.totals(None) == (0, 0) and r.guard.available() == 28_479
    # after the latch nothing is forwarded, whatever the request
    again = r.send(req(max_tokens=1024))
    assert again.status >= 400
    assert r.up.msgs() == []


def test_R3_exactly_1024_tokens_that_fit_are_forwarded(rig):
    r = rig(limit=28_480)
    resp = r.send(req(max_tokens=4000))
    assert resp.status == 200
    assert r.up.msgs()[0].body["max_tokens"] == 1024
    assert r.handle.budget_denied is False


# ------------------------------------------------------------------------------ R4


def test_R4_usage_above_the_reservation_latches_and_nothing_further_is_forwarded(rig):
    r = rig()
    r.up.queue.append(sse_reply(input_tokens=2000, output_tokens=1500))  # 38,000 against 28,000
    r.send(req(max_tokens=1000))
    assert r.wait(lambda: r.handle.accounting_error)
    assert cost(OPUS, input=2000, output=1500) == 38_000
    row = r.rows(1)[0]
    assert row["reserved_microusd"] == 28_000
    assert row["known_microusd"] == 38_000 and row["unknown_microusd"] == 0  # ruling 45
    assert r.handle.budget_denied is False
    before = len(r.up.everything())
    again = r.send(req(max_tokens=1000))
    assert again.status >= 400
    assert len(r.up.everything()) == before, "a request was forwarded after the latch"
    assert len(r.up.msgs()) == 1


def test_R4_cache_charges_above_the_reservation_also_latch(rig):
    r = rig()
    # 1,800 plain + 2,000 unsplit cache-creation tokens at the 1-hour rate: far above 28,000
    r.up.queue.append(sse_reply(input_tokens=1800, cache_creation=2000, output_tokens=1000))
    r.send(req(max_tokens=1000))
    assert r.wait(lambda: r.handle.accounting_error)
    assert r.rows(1)[0]["known_microusd"] == cost(OPUS, input=1800, cache_write_1h=2000, output=1000)


# ------------------------------------------------------------------------------ R5


def _no_usage_stream():
    start = {"type": "message_start", "message": {"id": "msg_01", "type": "message",
                                                  "role": "assistant", "content": []}}
    return ("event: message_start\ndata: %s\n\nevent: message_stop\ndata: {\"type\": \"message_stop\"}\n\n"
            % json.dumps(start)).encode()


def _stream_without_message_delta():
    full = sse(input_tokens=2000, output_tokens=300, early_delta=False).decode()
    return full[:full.index("event: message_delta")].encode()


UNREADABLE = {
    "sse_without_usage": Reply(200, _no_usage_stream(), "text/event-stream"),
    "sse_cut_before_message_delta": Reply(200, _stream_without_message_delta(), "text/event-stream"),
    "json_without_usage": jreply(200, {"id": "msg_01", "type": "message", "content": []}),
    "json_usage_not_numbers": jreply(200, {"id": "msg_01", "type": "message", "content": [],
                                           "usage": {"input_tokens": "many", "output_tokens": None}}),
    "not_json_at_all": Reply(200, b"<html>gateway</html>", "text/html"),
}


@pytest.mark.parametrize("name", sorted(UNREADABLE))
def test_R5_unreadable_usage_charges_the_full_reservation_as_unknown(rig, name):
    r = rig()
    r.up.queue.append(UNREADABLE[name])
    r.send(req(max_tokens=1000))
    row = r.rows(1)[0]
    assert row["reserved_microusd"] == 28_000
    assert row["known_microusd"] == 0 and row["unknown_microusd"] == 28_000
    assert r.guard.totals(None) == (0, 28_000)
    assert r.handle.accounting_error is False and r.handle.budget_denied is False


def test_R5_unknown_spend_stays_held_against_the_budget(rig):
    r = rig(limit=100_000)
    r.up.queue.append(UNREADABLE["json_without_usage"])
    r.send(req(max_tokens=1000))
    r.rows(1)
    assert r.guard.available() == 100_000 - 28_000


# ------------------------------------------------------------------------------ R6


COUNT_FAILURES = {
    "http_500": lambda body: jreply(500, {"error": "boom"}),
    "http_429": lambda body: jreply(429, {"error": "slow down"}),
    "http_400": lambda body: jreply(400, {"error": "bad"}),
    "not_json": lambda body: Reply(200, b"not json", "text/plain"),
    "no_input_tokens": lambda body: jreply(200, {}),
    "input_tokens_not_a_number": lambda body: jreply(200, {"input_tokens": "lots"}),
    "negative": lambda body: jreply(200, {"input_tokens": -5}),
    "dropped_connection": lambda body: None,
}


@pytest.mark.parametrize("name", sorted(COUNT_FAILURES))
def test_R6_count_tokens_failure_refuses_the_request_and_never_forwards(rig, name):
    r = rig()
    r.up.count = COUNT_FAILURES[name]
    resp = r.send(req(max_tokens=1000))
    assert 400 <= resp.status < 600
    assert r.up.msgs() == []
    assert r.guard.totals(None) == (0, 0) and r.guard.available() == 10_000_000
    assert r.handle.accounting_error is False


def test_R6_unreachable_upstream_refuses_the_request(rig):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()  # nothing listens here now
    r = rig(upstream="http://127.0.0.1:%d" % port)
    resp = r.send(req(max_tokens=1000))
    assert 400 <= resp.status < 600
    assert r.guard.totals(None) == (0, 0)
    assert r.up.everything() == []


def test_R6_one_failed_count_does_not_poison_the_next_request(rig):
    r = rig()
    r.up.count = COUNT_FAILURES["http_500"]
    assert r.send().status >= 400
    r.up.set_count(2000)
    assert r.send().status == 200
    assert len(r.up.msgs()) == 1


# ------------------------------------------------------------------------------ R7


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
@pytest.mark.parametrize("key", [None, "", "wrong-key", REAL_KEY], ids=["absent", "empty", "wrong", "real_key"])
def test_R7_wrong_client_key_is_401_and_never_forwarded(rig, path, key):
    r = rig()
    resp = r.post(path, req(), key=key)
    assert resp.status == 401
    assert r.up.everything() == []
    assert r.handle.calls == [] and r.guard.totals(None) == (0, 0)


@pytest.mark.parametrize("path", ["/v1/models", "/v1/complete", "/v1/messages/batches",
                                  "/v1/messages/extra", "/", "/v1/organizations"])
def test_R7_other_paths_are_404_and_never_forwarded(rig, path):
    r = rig()
    assert r.post(path, req()).status == 404
    assert r.request("GET", path).status == 404
    assert r.up.everything() == []


@pytest.mark.parametrize("model", ["claude-sonnet-4-5", "claude-opus-4-1", "claude-opus-5-5-latest",
                                   "gpt-5", "", None], ids=str)
def test_R7_other_models_are_400_and_never_forwarded(rig, model):
    r = rig()
    body = req()
    if model is None:
        del body["model"]
    else:
        body["model"] = model
    assert r.send(body).status == 400
    assert r.up.everything() == []
    assert r.handle.calls == [] and r.guard.totals(None) == (0, 0)


@pytest.mark.parametrize("model", [OPUS, HAIKU])
def test_R7_speed_fast_is_400_and_never_forwarded(rig, model):
    r = rig()
    assert r.send(req(model=model, speed="fast")).status == 400
    assert r.up.everything() == []


def test_R7_a_body_that_is_not_json_is_400_and_never_forwarded(rig):
    r = rig()
    assert r.post("/v1/messages", b"{not json").status == 400
    assert r.up.everything() == []


def test_R7_haiku_is_allowed_and_priced_at_its_own_rates(rig):
    r = rig()
    r.up.set_count(3000)
    r.up.queue.append(sse_reply(input_tokens=1000, output_tokens=400, model=HAIKU))
    resp = r.send(req(model=HAIKU, max_tokens=800))
    assert resp.status == 200
    assert cost(HAIKU, input=3000, output=800) == 3500
    row = r.rows(1)[0]
    assert row["reserved_microusd"] == 3500 and r.reserves == [3500]
    assert row["known_microusd"] == cost(HAIKU, input=1000, output=400) == 1500


# ------------------------------------------------------------------------------ R8 (relay side)


def test_R8_real_key_appears_in_no_row_log_or_output(rig, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    r = rig()
    r.send()
    r.up.queue.append(jreply(500, {"error": "upstream said %s is invalid" % REAL_KEY}))
    r.send()
    r.post("/v1/messages", req(), key="wrong")
    r.post("/v1/nothing", req())
    r.up.count = lambda body: jreply(400, {"error": "key %s rejected" % REAL_KEY})
    r.send()
    r.rows(1)
    r.handle.stop()
    out, err = capsys.readouterr()
    everything = json.dumps(r.handle.calls) + repr(r.handle) + caplog.text + out + err
    assert REAL_KEY not in everything


# ------------------------------------------------------------------------------ R9


CC_1H = {"type": "ephemeral", "ttl": "1h"}
CC_5M = {"type": "ephemeral"}
CC_5M_EXPLICIT = {"type": "ephemeral", "ttl": "5m"}


def _system_cc(cc):
    return {"system": [{"type": "text", "text": "s", "cache_control": cc}]}


def _tool_cc(cc):
    return {"tools": [{"name": "Read", "description": "d", "input_schema": {"type": "object"},
                       "cache_control": cc}]}


def _message_cc(cc):
    return {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "hello", "cache_control": cc}]}]}


R9_CASES = {
    "system_1h": (_system_cc(CC_1H), "cache_write_1h"),
    "tool_1h": (_tool_cc(CC_1H), "cache_write_1h"),
    "message_1h": (_message_cc(CC_1H), "cache_write_1h"),
    "system_5m_default": (_system_cc(CC_5M), "cache_write_5m"),
    "system_5m_explicit": (_system_cc(CC_5M_EXPLICIT), "cache_write_5m"),
    "tool_5m": (_tool_cc(CC_5M), "cache_write_5m"),
    "message_5m": (_message_cc(CC_5M), "cache_write_5m"),
    "mixed_5m_and_1h_takes_1h": (dict(_system_cc(CC_5M), **_tool_cc(CC_1H)), "cache_write_1h"),
    "no_cache_control": ({}, "input"),
}


@pytest.mark.parametrize("name", sorted(R9_CASES))
def test_R9_input_is_reserved_at_the_highest_rate_the_body_can_incur(rig, name):
    extra, rate_name = R9_CASES[name]
    r = rig()
    r.up.set_count(2000)
    resp = r.send(req(max_tokens=1000, **extra))
    assert resp.status == 200
    expected = cost(OPUS, **{rate_name: 2000, "output": 1000})
    assert expected == {"cache_write_1h": 36_000, "cache_write_5m": 30_000, "input": 28_000}[rate_name]
    assert r.reserves == [expected]
    assert r.rows(1)[0]["reserved_microusd"] == expected


def test_R9_the_1h_reservation_is_what_the_budget_is_held_to(rig):
    # At the 1-hour rate 2,000 input tokens cost 16,000, so 1,199 output tokens fit in 39,990
    # (39,980). At the plain rate (8,000) 1,599 would fit: the lowering must use the 1-hour rate.
    r = rig(limit=39_990)
    r.send(req(max_tokens=3000, **_system_cc(CC_1H)))
    assert r.up.msgs()[0].body["max_tokens"] == (39_990 - 16_000) // 20 == 1199


# ------------------------------------------------------------------------------ R10


def _answer(form, **usage):
    if form == "sse":
        return sse_reply(**usage)
    return Reply(200, json.dumps(message_json(**usage)).encode())


@pytest.mark.parametrize("form", ["sse", "json"])
def test_R10_cache_split_is_settled_with_each_rate(rig, form):
    r = rig()
    r.up.set_count(5000)
    r.up.queue.append(_answer(form, input_tokens=100, cache_read=3001, cache_creation=700,
                              split=(200, 500), output_tokens=400))
    r.send(req(max_tokens=1000, stream=(form == "sse"), **_system_cc(CC_1H)))
    expected = cost(OPUS, input=100, cache_read=3001, cache_write_5m=200, cache_write_1h=500,
                    output=400)
    assert expected == 14_001  # 14,000.2 rounded up once
    row = r.rows(1)[0]
    assert row["reserved_microusd"] == 60_000
    assert row["known_microusd"] == 14_001 and row["unknown_microusd"] == 0
    assert r.guard.totals(None) == (14_001, 0)


@pytest.mark.parametrize("form", ["sse", "json"])
def test_R10_cache_creation_without_the_split_is_priced_at_the_1h_rate(rig, form):
    r = rig()
    r.up.set_count(5000)
    r.up.queue.append(_answer(form, input_tokens=0, cache_creation=1000, output_tokens=100))
    r.send(req(max_tokens=1000, stream=(form == "sse"), **_system_cc(CC_5M)))
    at_1h = cost(OPUS, cache_write_1h=1000, output=100)
    at_5m = cost(OPUS, cache_write_5m=1000, output=100)
    assert (at_1h, at_5m) == (10_000, 7_000)
    assert r.rows(1)[0]["known_microusd"] == at_1h
    assert r.guard.totals(None) == (at_1h, 0)


def test_R10_one_ceiling_for_the_whole_request_not_one_per_component(rig):
    r = rig()
    r.up.set_count(1000)
    r.up.queue.append(sse_reply(input_tokens=3, cache_read=1, output_tokens=3, model=HAIKU))
    r.send(req(model=HAIKU, max_tokens=1024))
    # 1.5 + 0.5 + 7.5 = 9.5 microdollars; per-component rounding would give 2 + 1 + 8 = 11
    assert cost(HAIKU, input=3, cache_read=1, output=3) == 10
    assert r.rows(1)[0]["known_microusd"] == 10
    assert r.guard.totals(None) == (10, 0)


def test_R10_haiku_split_uses_the_haiku_write_rates(rig):
    r = rig()
    r.up.set_count(1000)
    r.up.queue.append(sse_reply(input_tokens=1, cache_creation=10, split=(7, 3), output_tokens=1,
                                model=HAIKU))
    r.send(req(model=HAIKU, max_tokens=1024))
    # 0.5 + 4.375 + 3.0 + 2.5 = 10.375, rounded up
    assert cost(HAIKU, input=1, cache_write_5m=7, cache_write_1h=3, output=1) == 11
    assert r.rows(1)[0]["known_microusd"] == 11


def test_R10_the_last_message_delta_sets_the_output_tokens(rig):
    r = rig()
    r.up.queue.append(sse_reply(input_tokens=1000, output_tokens=250, early_delta=True))
    r.send(req(max_tokens=1000))
    assert r.rows(1)[0]["known_microusd"] == cost(OPUS, input=1000, output=250) == 9_000


# ------------------------------------------------------------------------------ R8 (agent side)


class StubSpend(object):
    def __init__(self, available=3_000_000):
        self._available = available

    def available(self):
        return self._available

    def reserve(self, arm, maximum):
        return 1

    def settle(self, reservation, actual):
        pass

    def totals(self, arm=None):
        return (0, 0)


def relay_stub(port=45873, **latches):
    stub = types.SimpleNamespace(url="http://127.0.0.1:%d" % port,
                                 client_key="relay-client-key-0123456789abcdef",
                                 stop=lambda: None, calls=[], accounting_error=False,
                                 budget_denied=False, leak_detected=False)
    for name, value in latches.items():
        setattr(stub, name, value)
    return stub


def make_workspace(tmp_path, arm="c"):
    base = tmp_path / "run" / arm
    ws = contracts.Workspace(root=base / "tree", home=base / "home", config=base / "config",
                             tmp=base / "tmp")
    for d in (ws.root, ws.home, ws.config, ws.tmp):
        d.mkdir(parents=True)
    return ws


def credentials():
    return contracts.Credentials(darkbloom="D_TEST_CREDENTIAL_123456789", anthropic=REAL_KEY)


def make_request(turns=10, seconds=120):
    return contracts.Request(task="Fix it.", test="true", apply=False,
                             limits=contracts.Limits(turns=turns, seconds=seconds,
                                                     budget_microusd=3_000_000), mode="cascade")


@pytest.fixture
def private_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", REAL_KEY)  # the parent process holds the real key
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
    return home


def captured_launch(monkeypatch, tmp_path, arm, handle):
    """run_agent up to the child launch: returns (argv, env) the child would have got."""
    bindir = tmp_path / "stub-bin"
    bindir.mkdir(parents=True, exist_ok=True)
    claude = bindir / "claude"
    claude.write_text("#!/bin/sh\nexit 0\n")
    claude.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    seen = {}

    def fake_run_child(argv, cwd, env, *args, **kwargs):
        seen["argv"], seen["env"] = list(argv), dict(env)
        return types.SimpleNamespace(returncode=0), False

    monkeypatch.setattr(importlib.import_module("bloomcall.runner"), "_run_child", fake_run_child)
    ws = make_workspace(tmp_path, arm)
    runner.run_agent(arm, make_request(), ws, credentials(), handle, StubSpend(),
                     time.monotonic() + 60, time.monotonic)
    assert "argv" in seen, "run_agent never launched the child"
    return seen["argv"], seen["env"]


def profile_of(argv):
    return argv[argv.index("-p") + 1]


def test_R8_claude_env_points_at_the_relay_and_holds_no_real_key(tmp_path, private_home):
    handle = relay_stub()
    env = runner._agent_env("c", make_workspace(tmp_path), credentials(), handle)
    assert env["ANTHROPIC_BASE_URL"] == handle.url
    assert env["ANTHROPIC_API_KEY"] == handle.client_key
    assert not any(REAL_KEY in v for v in env.values())
    assert not any("api.anthropic.com" in v for v in env.values())
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "DARKBLOOM_API_KEY"):
        assert name not in env


def test_R8_claude_arm_cannot_be_launched_without_a_relay(tmp_path, private_home):
    with pytest.raises(contracts.BloomError) as exc:
        runner._agent_env("c", make_workspace(tmp_path), credentials(), None)
    assert exc.value.code == "agent_launch_failed"


def test_R8_the_launched_claude_gets_the_relay_url_and_client_key_and_no_real_key_anywhere(
        tmp_path, monkeypatch, private_home):
    handle = relay_stub()
    argv, env = captured_launch(monkeypatch, tmp_path, "c", handle)
    assert env["ANTHROPIC_BASE_URL"] == handle.url and env["ANTHROPIC_API_KEY"] == handle.client_key
    assert REAL_KEY not in json.dumps(env) and REAL_KEY not in json.dumps(argv)
    assert "--max-budget-usd" in argv  # still passed as a second line of defence


@pytest.mark.macos_only  # reads the sandbox-exec profile text; Linux has L5
def test_R8_claude_sandbox_reaches_only_the_relays_loopback_port(tmp_path, monkeypatch, private_home):
    handle = relay_stub(port=45873)
    argv, _env = captured_launch(monkeypatch, tmp_path, "c", handle)
    profile = profile_of(argv)
    assert 'localhost:45873' in profile
    assert '(remote ip "localhost:*")' not in profile, "every loopback port is open"
    assert '(remote tcp "*:443")' not in profile, "outbound HTTPS is open"
    assert '(remote udp "*:53")' not in profile, "DNS is open"
    assert "api.anthropic.com" not in profile
    assert "mDNSResponder" in profile  # the resolver socket stays denied, as for arm d
    assert REAL_KEY not in " ".join(argv)


def test_R8_claude_sandbox_matches_the_darkbloom_sandbox_for_the_same_port(tmp_path, monkeypatch,
                                                                         private_home):
    handle = relay_stub(port=45873)
    c_argv, _ = captured_launch(monkeypatch, tmp_path / "c", "c", handle)
    d_argv, _ = captured_launch(monkeypatch, tmp_path / "d", "d", handle)
    c_net = [l for l in profile_of(c_argv).splitlines() if "network" in l]
    d_net = [l for l in profile_of(d_argv).splitlines() if "network" in l]
    assert c_net == d_net


@pytest.mark.parametrize("latch,status", [("accounting_error", "accounting_error"),
                                          ("budget_denied", "budget_limit")])
def test_R8_a_relay_latch_stops_the_running_claude_agent_promptly(tmp_path, monkeypatch, private_home,
                                                                  latch, status):
    bindir = tmp_path / "agent-bin"
    bindir.mkdir()
    shutil.copy2(str(AGENT_FIXTURE), str(bindir / "claude"))
    (bindir / "script.json").write_text(json.dumps({"sleep": 60}))
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"))
    handle = relay_stub(**{latch: True})
    ws = make_workspace(tmp_path, "c")
    started = time.monotonic()
    result = runner.run_agent("c", make_request(), ws, credentials(), handle, StubSpend(),
                              time.monotonic() + 8, time.monotonic)
    took = time.monotonic() - started
    assert result.status == status
    assert took < 5, "the agent kept running for %.1f s after the relay latched" % took


# ------------------------------------------------------------------------------ R11: end to end

import tests.test_integration as TI  # noqa: E402  (its World is the integration world)

C_KEY = TI.C_KEY
D_KEY = TI.D_KEY
TEST_URL_VARIABLE = "BLOOMCALL_TEST_ANTHROPIC_URL"
BUDGET_MICRO = 300_000  # --budget 0.30


def scripted_anthropic(upstream):
    """Every count_tokens says 5,000 input tokens; every answer streams 5,000 in and
    min(max_tokens, 4,000) out. Charge for one request: 20,000 + 20 * output."""
    upstream.count = lambda body: jreply(200, {"input_tokens": 5000})

    def answer(body):
        return sse_reply(input_tokens=5000, output_tokens=min(body["max_tokens"], 4000))

    upstream.default = answer


class RelayWorld(TI.World):
    def __init__(self, tmp_path, monkeypatch, scripts):
        super().__init__(tmp_path, monkeypatch, scripts)
        shutil.copy(str(FIXTURES / "claude"), str(self.bin / "claude"))
        os.chmod(str(self.bin / "claude"), os.stat(str(self.bin / "claude")).st_mode | stat.S_IXUSR)
        self.anthropic = Upstream()
        scripted_anthropic(self.anthropic)

    def env(self, **changes):
        env = super().env(**changes)
        env[TEST_URL_VARIABLE] = self.anthropic.url
        return env

    def close(self):
        try:
            super().close()
        finally:
            self.anthropic.stop()


@pytest.fixture
def relay_world(tmp_path, monkeypatch):
    worlds = []

    def make(d=None, c=None):
        w = RelayWorld(tmp_path, monkeypatch, {"d": d or {}, "c": c or {}})
        worlds.append(w)
        return w

    yield make
    for w in worlds:
        w.close()


def handoff_world(relay_world, c_requests):
    return relay_world(d={"edits": {"calc.py": TI.STILL_WRONG}, "requests": 1},
                       c={"edits": {"calc.py": TI.FIXED}, "relay_requests": c_requests,
                          "cost": 9.99})  # the agent's own reported cost must not matter


def test_R11_claude_attempt_runs_through_the_relay_and_total_spend_stays_under_the_budget(relay_world):
    w = handoff_world(relay_world, [{"max_tokens": 8000}] * 3)
    code, out, err = w.run(w.argv("--budget", "0.30"))
    assert code == 0, (out, err)
    rec = w.record()
    assert rec["limits"]["budget_microusd"] == BUDGET_MICRO
    assert rec["handoff_reason"] == "tests_failed" and rec["winner"] == "claude"
    assert rec["claude"]["status"] == "accepted"

    # the Claude attempt reached Anthropic only through the relay, three times, each priced first
    msgs, counts = w.anthropic.msgs(), w.anthropic.counts()
    assert len(msgs) == 3 and len(counts) == 3
    assert all(m.headers["x-api-key"] == C_KEY for m in w.anthropic.everything())
    launches = w.control.by_arm("c")
    assert len(launches) == 1
    c_env = launches[0]["env"]
    assert "--max-budget-usd" in launches[0]["argv"]

    # money: two full-size requests, then max_tokens lowered to the largest value that fits
    d_spent = rec["darkbloom"]["known_microusd"] + rec["darkbloom"]["unknown_microusd"]
    assert d_spent == 39
    left_for_third = BUDGET_MICRO - d_spent - 2 * 100_000
    lowered = (left_for_third - 20_000) // 20
    assert lowered == 3998
    assert [m.body["max_tokens"] for m in msgs] == [8000, 8000, lowered]
    rows = rec["claude"]["calls"]
    assert len(rows) == 3, rows
    assert all(row["kind"] == "relay" for row in rows)
    assert not any(row["status"] == "session" for row in rows)
    assert all(set(ROW_FIELDS) <= set(row) for row in rows)
    assert [row["request"] for row in rows] == [1, 2, 3]
    assert [row["max_tokens"] for row in rows] == [8000, 8000, lowered]
    assert [row["reserved_microusd"] for row in rows] == [180_000, 180_000, 20_000 + 20 * lowered]
    assert [row["known_microusd"] for row in rows] == [100_000, 100_000, 20_000 + 20 * lowered]
    assert all(row["unknown_microusd"] == 0 for row in rows)
    assert rec["claude"]["known_microusd"] == sum(row["known_microusd"] for row in rows) == 299_960
    assert rec["claude"]["unknown_microusd"] == 0

    # total spend never exceeds --budget, in the record and in the guard
    assert rec["cost"]["accounted_microusd"] <= BUDGET_MICRO
    assert rec["cost"]["known_microusd"] == 299_960 + 39
    guard = w.spies[0]
    known, unknown = guard.totals(None)
    assert known + unknown <= BUDGET_MICRO

    # bytes reached the agent unchanged
    finish = [f for f in w.control.finishes if f["arm"] == "c"][0]
    assert finish["statuses"] == [200, 200, 200]
    assert finish["bodies"] == [
        sse(input_tokens=5000, output_tokens=out_n).decode() for out_n in (4000, 4000, lowered)]
    assert c_env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")


def test_R11_the_agent_holds_the_client_key_and_the_real_key_appears_nowhere(relay_world):
    w = handoff_world(relay_world, [{"max_tokens": 2000}])
    code, out, err = w.run(w.argv("--budget", "0.30", "--apply"))
    assert code == 0, (out, err)
    c_env = w.control.by_arm("c")[0]["env"]
    assert c_env["ANTHROPIC_API_KEY"] != C_KEY
    assert urlparse(c_env["ANTHROPIC_BASE_URL"]).hostname == "127.0.0.1"
    assert all(C_KEY not in v and D_KEY not in v for v in c_env.values())
    assert w.anthropic.msgs(), "the relay forwarded nothing"
    client_key = c_env["ANTHROPIC_API_KEY"]
    for seen in w.anthropic.everything():
        assert seen.headers["x-api-key"] == C_KEY
        assert client_key not in json.dumps(seen.headers) and client_key.encode() not in seen.raw
    texts = {"stdout": out.encode(), "stderr": err.encode()}
    for base in (w.home, w.repo):
        for dirpath, _dirs, files in os.walk(str(base)):
            for name in files:
                p = Path(dirpath) / name
                if not p.is_symlink():
                    texts[str(p)] = p.read_bytes()
    assert any(k.endswith("run.json") for k in texts) and any(k.endswith("change.patch") for k in texts)
    for where, data in texts.items():
        assert C_KEY.encode() not in data, "%s holds the real key" % where
    assert w.control.leaks == [], w.control.leaks


def test_R11_a_budget_too_small_for_1024_output_tokens_sends_nothing_to_anthropic(relay_world):
    # --budget 0.03: about 29,961 left for Claude; 5,000 input tokens cost 20,000, so at most
    # 498 output tokens fit, below the 1,024 floor.
    w = handoff_world(relay_world, [{"max_tokens": 8000}])
    w.run(w.argv("--budget", "0.03"))
    rec = w.record()
    assert w.anthropic.msgs() == []
    assert rec["cost"]["accounted_microusd"] <= 30_000
    known, unknown = w.spies[0].totals(None)
    assert known + unknown <= 30_000
    assert all(row["kind"] == "relay" for row in rec["claude"]["calls"])
